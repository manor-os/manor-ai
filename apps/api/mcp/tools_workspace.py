"""Inspect and edit a live Workspace: identity, operation drafts, workflows, skills, knowledge."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import replace
from typing import Any

from jsonschema import Draft202012Validator

from apps.api.mcp import transfers
from apps.api.mcp.manor_api import ManorApiError
from apps.api.mcp.registry import (
    Tool, ToolContext, ToolError, boolean, obj, require, require_path_id, route, string, workspace_argument,
)
from apps.api.mcp.workspace_operation_schemas import OPERATION_PAYLOAD_SCHEMAS
from packages.core.change_origin import CHANGE_SOURCES
from packages.core.constants.workflow import WorkflowRunStatus
from packages.core.models.base import generate_ulid
from packages.core.services.workspace_change_service import TARGET_KINDS as CHANGE_TARGET_KINDS
from packages.core.services.workspace_operation_service import (
    OPERATION_PATCH_OP_CATALOG,
    operation_draft_review_fingerprint,
)

_WS = route("/api/v1/workspaces")

logger = logging.getLogger(__name__)

# Supplement only MCP's public descriptors; the in-product catalog and runtime
# validation retain their own contracts. Undescribed internal operations cannot
# silently become MCP-callable, and existing canonical schemas take precedence.
PUBLISHED_OPERATIONS = tuple(
    replace(entry, payload_schema=entry.payload_schema if entry.payload_schema is not None
            else OPERATION_PAYLOAD_SCHEMAS[entry.canonical])
    for entry in OPERATION_PATCH_OP_CATALOG
    if entry.payload_schema is not None or entry.canonical in OPERATION_PAYLOAD_SCHEMAS
)
_PUBLISHED_NAMES = [entry.canonical for entry in PUBLISHED_OPERATIONS]
_CANONICAL_NAMES = {name: entry.canonical for entry in PUBLISHED_OPERATIONS
                    for name in (entry.canonical, *entry.aliases)}
_PAYLOAD_VALIDATORS = {entry.canonical: Draft202012Validator(entry.payload_schema) for entry in PUBLISHED_OPERATIONS}
_PATCH_SCHEMA = {"oneOf": [
    {"type": "object", "properties": {
        "op": {"type": "string", "enum": [entry.canonical, *entry.aliases]},
        "payload": entry.payload_schema,
    }, "required": ["op", "payload"], "additionalProperties": False}
    for entry in PUBLISHED_OPERATIONS
]}


def operation_tool_name(operation: str) -> str:
    return "stage_workspace_" + operation.replace(".", "_")

_LIST_KEYS = ("id", "name", "description", "kind", "category", "status", "can_manage",
              "blueprint_update", "created_at", "updated_at")


async def whoami(ctx: ToolContext, args: dict) -> Any:
    me = await ctx.api.get(route("/api/v1/auth/me"))
    answer = {key: me.get(key) for key in (
        "id", "email", "role", "entity_id", "staff_role_name", "memberships", "permissions",
    )}
    # An access key made for one Workspace reaches nothing else.
    answer["workspace_id"] = (ctx.claims or {}).get("ws")
    return answer


async def list_workspaces(ctx: ToolContext, args: dict) -> Any:
    rows = await ctx.api.get(_WS, initialize=False, view="summary")
    return [{key: row.get(key) for key in _LIST_KEYS} for row in rows]


async def get_workspace(ctx: ToolContext, args: dict) -> Any:
    workspace = await ctx.api.get(route(_WS + "/{workspace_id}", args), initialize=False)
    result: dict[str, Any] = {"workspace": workspace}
    sections = set(args.get("include") or ["app_view"])
    if "app_view" in sections:
        result["app_view"] = await ctx.api.get(
            route(_WS + "/{workspace_id}/app-view", args), include_catalog=False, initialize=False,
        )
    if "agents" in sections:
        result["agents"] = await ctx.api.get(route(_WS + "/{workspace_id}/agents", args))
    if "operation_state" in sections:
        current = await ctx.api.get(route(_WS + "/{workspace_id}/operation/current", args))
        result["operation_state"] = current.get("state")
    return result


async def describe_operations(ctx: ToolContext, args: dict) -> Any:
    return {
        "summary": "Optional reference for operations already exposed as individual stage tools. "
                   "Each stage returns validation, diff and review_fingerprint. "
                   "App project cards support context.summary referencing a summary block of the same project source. "
                   "apply_workspace_change commits the reviewed draft atomically. "
                   "stage_workspace_change batches these same public operations; no additional operations are enabled.",
        "patch_schema": _PATCH_SCHEMA,  # Retain the existing optional catalog response key.
        "operations": [{"operation": entry.canonical, "tool": operation_tool_name(entry.canonical),
                        "description": entry.summary, "payload_schema": entry.payload_schema}
                       for entry in PUBLISHED_OPERATIONS],
    }


async def stage_change(ctx: ToolContext, args: dict) -> Any:
    patches = require(args, "patches")
    if not isinstance(patches, list):
        raise ToolError("'patches' must be a list of {op, payload} objects")
    for index, patch in enumerate(patches):
        if (not isinstance(patch, dict) or set(patch) != {"op", "payload"}
                or not isinstance(patch.get("op"), str) or patch["op"] not in _CANONICAL_NAMES):
            raise ToolError(f"patches[{index}] requires a published operation name and payload")
        error = next(_PAYLOAD_VALIDATORS[_CANONICAL_NAMES[patch["op"]]].iter_errors(patch["payload"]), None)
        if error is not None:
            path = ".".join(str(part) for part in error.absolute_path)
            raise ToolError(f"patches[{index}].payload{'.' + path if path else ''} must match the published operation's "
                            f"{error.validator} constraint: {error.validator_value}")
    patches = [{"op": _CANONICAL_NAMES[patch["op"]], "payload": patch["payload"]} for patch in patches]
    body = {"patches": patches, "allowed_patch_operations": _PUBLISHED_NAMES}
    draft_id = args.get("draft_id")
    if draft_id:
        draft = await ctx.api.patch(route(_WS + "/{workspace_id}/operation/drafts/{draft_id}", args), body)
    else:
        draft = await ctx.api.post(route(_WS + "/{workspace_id}/operation/drafts", args), body)
    draft_id = draft["id"]
    # Create/patch already validates and returns one consistent review snapshot.
    # Separate validate/diff requests could bind a fingerprint to another edit.
    return {
        "draft_id": draft_id,
        "base_revision": draft.get("base_revision"),
        "patches": draft.get("patches"),
        "validation": draft.get("validation"),
        "diff": draft.get("diff"),
        "review_fingerprint": operation_draft_review_fingerprint(draft),
    }


async def app_view_audience(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.get(route(_WS + "/{workspace_id}/app-view/design/audience", args))


async def test_app_view(ctx: ToolContext, args: dict) -> Any:
    params = {"draft_id": args["draft_id"]} if args.get("draft_id") else {}
    return await ctx.api.get(route(_WS + "/{workspace_id}/app-view/test", args), **params)


async def dismiss_app_project(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.post(
        route(_WS + "/{workspace_id}/app-view/components/{component_key}/contexts/{project_id}/dismiss", args), {},
        params={key: args[key] for key in ("block", "context_id") if args.get(key)},
    )


# A design takes one to a few minutes, longer than many MCP clients wait for a
# call. It runs as the REST route in a task of its own that outlives the call;
# its state is kept in Redis so any API process can answer the caller's poll.
_DESIGNS: set[asyncio.Task] = set()
_DESIGN_KEY = "mcp:app_design:"
_DESIGN_TTL_SECONDS = 3600
# One design runs at most one designer wave (15 minutes); one still working
# after this was cut off with the API process that ran it.
_DESIGN_STALE_SECONDS = 1200
# Under the ~60 s some clients give a call (Claude Code on staging gave up on a
# reply sent at 60.05 s); the Architect turn waits as long.
_DEFAULT_DESIGN_WAIT_SECONDS = 30
_MAX_DESIGN_WAIT_SECONDS = 90


async def _design_redis():
    from packages.core.cache import _get_redis

    return await _get_redis()


def _design_result(result: dict) -> dict:
    draft = result["draft"]
    return {
        "status": "done",
        "draft_id": draft["id"],
        "candidate": result.get("candidate"),
        "recipes": result.get("recipes"),
        "warnings": result.get("warnings"),
        "design_notes": result.get("design_notes"),
        "self_check": result.get("self_check"),
        "page_shot": result.get("page_shot"),
        "validation": draft.get("validation"),
        "diff": draft.get("diff"),
        "review_fingerprint": operation_draft_review_fingerprint(draft),
    }


def _design_failure(exc: BaseException) -> dict:
    detail = exc.detail if isinstance(exc, ManorApiError) else None
    if isinstance(exc, ManorApiError) and exc.status_code < 500:
        detail = detail if isinstance(detail, dict) else {"error": str(detail or exc)}
        return {"status": "failed", "error": detail.get("error") or str(exc), "design_notes": detail.get("design_notes")}
    return {"status": "failed", "error": "The design stopped for a technical reason; call design_workspace_app_view again."}


def _design_waiting(design_id: str, ws_id: str) -> dict:
    return {"design_id": design_id, "status": "working",
            "next_step": (f"The App designer is still working. Call get_workspace_app_design with "
                          f"workspace_id={ws_id} and design_id={design_id} until status is not working; "
                          "do not call design_workspace_app_view again meanwhile.")}


async def design_app_view(ctx: ToolContext, args: dict) -> Any:
    ws_id = require(args, "workspace_id")
    body = {"brief": require(args, "brief")}
    for key in ("feedback", "draft_id", "audience"):
        if args.get(key):
            body[key] = args[key]
    call = ctx.api.post(route(_WS + "/{workspace_id}/app-view/design", args), body)
    redis = await _design_redis()
    if redis is None:  # Nowhere to read a later answer from: wait for this one.
        return _design_result(await call)
    design_id = generate_ulid()
    key = _DESIGN_KEY + design_id
    owner = {"user_id": ctx.user_id, "entity_id": ctx.entity_id, "workspace_id": ws_id}
    await redis.set(key, json.dumps({**owner, "status": "working", "started_at": time.time()}),
                    ex=_DESIGN_TTL_SECONDS)

    async def run() -> dict:
        try:
            state = _design_result(await call)
        except Exception as exc:
            # A refused design is the caller's to read; log what is not.
            if not (isinstance(exc, ManorApiError) and exc.status_code < 500):
                logger.warning("App design from MCP failed: %r", exc)
            state = _design_failure(exc)
        await redis.set(key, json.dumps({**owner, **state}, ensure_ascii=False), ex=_DESIGN_TTL_SECONDS)
        return state

    task = asyncio.get_running_loop().create_task(run())
    _DESIGNS.add(task)
    task.add_done_callback(_DESIGNS.discard)
    wait = min(max(float(args.get("wait_seconds", _DEFAULT_DESIGN_WAIT_SECONDS) or 0), 0), _MAX_DESIGN_WAIT_SECONDS)
    done, _ = await asyncio.wait({task}, timeout=wait)
    if not done:
        return _design_waiting(design_id, ws_id)
    state = task.result()
    if state["status"] == "failed":
        raise ToolError(json.dumps({key: state[key] for key in ("error", "design_notes") if state.get(key)},
                                   ensure_ascii=False))
    return {**state, "design_id": design_id}


async def get_app_design(ctx: ToolContext, args: dict) -> Any:
    ws_id, design_id = require(args, "workspace_id"), require(args, "design_id")
    redis = await _design_redis()
    raw = await redis.get(_DESIGN_KEY + design_id) if redis is not None and len(design_id) <= 64 else None
    state = json.loads(raw) if raw else None
    if not state or (state.get("user_id"), state.get("entity_id"), state.get("workspace_id")) != (
            ctx.user_id, ctx.entity_id, ws_id):
        raise ToolError(f"No App design {design_id} for this Workspace; designs are kept for an hour.")
    if state["status"] == "working":
        if time.time() - float(state.get("started_at") or 0) > _DESIGN_STALE_SECONDS:
            return {"design_id": design_id, "status": "stopped",
                    "next_step": "The design was cut off before it finished; call design_workspace_app_view again."}
        return _design_waiting(design_id, ws_id)
    return {"design_id": design_id, **{key: value for key, value in state.items()
                                       if key not in {"user_id", "entity_id", "workspace_id", "started_at"}}}


async def apply_change(ctx: ToolContext, args: dict) -> Any:
    fingerprint = require(args, "review_fingerprint")
    if not Draft202012Validator({"type": "string", "pattern": "^[0-9a-f]{64}$"}).is_valid(fingerprint):
        raise ToolError("review_fingerprint must come from the reviewed stage result; refresh the draft with patches: [] if needed")
    return await ctx.api.post(
        route(_WS + "/{workspace_id}/operation/drafts/{draft_id}/apply", args), {
            "user_confirmation": True, "expected_review_fingerprint": fingerprint,
            "allowed_patch_operations": _PUBLISHED_NAMES,
        },
    )


async def discard_change(ctx: ToolContext, args: dict) -> Any:
    draft = await ctx.api.post(route(_WS + "/{workspace_id}/operation/drafts/{draft_id}/discard", args))
    return {"draft_id": draft.get("id"), "status": draft.get("status")}


async def _devops_enabled(ctx: ToolContext) -> bool:
    """Only developer accounts (the workspace_devops flag) have the developer tools."""
    from packages.core.database import async_session
    from packages.core.services import feature_flags

    try:
        async with async_session() as db:
            return await feature_flags.is_enabled(
                db, feature_flags.WORKSPACE_DEVOPS_FLAG, entity_id=ctx.entity_id, user_id=ctx.user_id,
            )
    except Exception as exc:  # noqa: BLE001 - the tools stay hidden when it cannot be told
        logger.info("workspace_devops availability unknown: %s", exc)
        return False


async def list_workspace_changes(ctx: ToolContext, args: dict) -> Any:
    if args.get("change_id"):
        return await ctx.api.get(route(_WS + "/{workspace_id}/changes/{change_id}", args))
    params = {key: args.get(key) for key in ("since", "until", "target_kind", "target_id", "source", "cursor", "limit")}
    if args.get("include_content"):
        params["include_content"] = True
    return await ctx.api.get(route(_WS + "/{workspace_id}/changes", args), **params)


async def revert_workspace_change(ctx: ToolContext, args: dict) -> Any:
    body = {key: args[key] for key in ("dry_run", "fingerprint") if args.get(key) is not None}
    return await ctx.api.post(route(_WS + "/{workspace_id}/changes/{change_id}/revert", args), body)


async def get_workspace_drift(ctx: ToolContext, args: dict) -> Any:
    deep = True if args.get("deep") else None
    return await ctx.api.get(route(_WS + "/{workspace_id}/drift", args), deep=deep)


_WORKFLOW_FIELDS = ("name", "description", "steps", "trigger_type", "trigger_config",
                    "variables", "category", "tags", "workspace_id", "visibility", "icon")


async def upsert_workflow(ctx: ToolContext, args: dict) -> Any:
    from packages.core.services.workflow_service import validate_workflow_steps, workflow_variable_names

    workflow_id = args.get("workflow_id")
    steps = args.get("steps")
    if steps is not None:
        report = validate_workflow_steps(steps, variable_names=workflow_variable_names(args.get("variables")))
        if args.get("dry_run") or not report.get("valid"):
            return {"saved": False, "validation": report}
    elif args.get("dry_run"):
        raise ToolError("dry_run validates 'steps'; pass them")
    body = {key: args[key] for key in _WORKFLOW_FIELDS if key in args}
    if isinstance(body.get("variables"), list):
        if any(not isinstance(row, dict) or not isinstance(row.get("key"), str) or not row["key"].strip()
               for row in body["variables"]):
            raise ToolError("Each Workflow variable requires a nonempty key")
        body["variables"] = {row["key"]: row.get("default") for row in body["variables"]}
    if workflow_id:
        body.pop("workspace_id", None)
        if args.get("expected_version") is not None:
            body["expected_version"] = args["expected_version"]
        workflow = await ctx.api.put(route("/api/v1/workflows/{workflow_id}", args), {**body, "validate_steps": True})
    else:
        require(args, "name")
        require(args, "steps")
        workflow = await ctx.api.post(route("/api/v1/workflows"), body)
    return {"saved": True, "workflow": workflow}


async def run_workflow(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.post(route("/api/v1/workflows/{workflow_id}/run", args), {
        "variables": args.get("variables") or {},
        "trigger_data": args.get("trigger_data") or {},
        "execute": args.get("wait", True),
        "queue": not args.get("wait", True),
        **({"capture": "full"} if args.get("capture") == "full" else {}),
    })


async def list_run_input_choices(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.get(
        route("/api/v1/workflows/{workflow_id}/run-inputs/{input_key:name}/choices", args),
        workspace_id=require(args, "workspace_id"),
    )


async def list_workspace_flows(ctx: ToolContext, args: dict) -> Any:
    bindings = await ctx.api.get(route("/api/v1/workflows/bindings"), workspace_id=require(args, "workspace_id"))
    return {"flows": [{
        "binding_id": row.get("id"),
        "workflow_id": row.get("workflow_id"),
        "name": row.get("name"),
        "slug": (row.get("config") or {}).get("workspace_blueprint_workflow_slug"),
        "trigger_type": row.get("trigger_type"),
        "enabled": row.get("enabled"),
        "status": row.get("status"),
        "variables": row.get("variables") or {},
    } for row in bindings or [] if isinstance(row, dict)]}


async def get_workflow(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.get(route("/api/v1/workflows/{workflow_id}", args))


async def get_workflow_run(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.get(route("/api/v1/workflows/runs/{run_id}", args), detail=bool(args.get("detail", True)))


async def retry_workflow_run(ctx: ToolContext, args: dict) -> Any:
    body: dict[str, Any] = {"execute": args.get("execute", True)}
    for key in ("from_step_id", "variables", "supplied_output"):
        if args.get(key) is not None:
            body[key] = args[key]
    return await ctx.api.post(route("/api/v1/workflows/runs/{run_id}/retry", args), body)


async def revise_workflow_result(ctx: ToolContext, args: dict) -> Any:
    body: dict[str, Any] = {"notes": require(args, "notes")}
    if args.get("unit_versions") is not None:
        body["unit_versions"] = args["unit_versions"]
    return await ctx.api.post(route("/api/v1/workflows/runs/{run_id}/revise", args), body)


_RUN_STATUSES = [status.value for status in WorkflowRunStatus]


async def list_workflow_runs(ctx: ToolContext, args: dict) -> Any:
    params = {key: args.get(key) for key in (
        "workspace_id", "workflow_id", "binding_id", "since", "until", "cursor", "limit",
        "include_test", "include_nested",
    )}
    status = args.get("status")
    if status:
        params["status"] = [status] if isinstance(status, str) else list(status)
    runs, headers = await ctx.api.get_with_headers(route("/api/v1/workflows/runs"), **params)
    return {"runs": runs, "next_cursor": headers.get("X-Next-Cursor") or None}


def _listed_run(args: dict) -> dict:
    # These tools sit beside list_workflow_runs, so a bad id points there.
    return {"run_id": require_path_id(args, "run_id", listed_by="list_workflow_runs")}


async def get_workflow_run_trace(ctx: ToolContext, args: dict) -> Any:
    if args.get("capture_id"):
        record = {
            **_listed_run(args),
            "capture_id": require_path_id(args, "capture_id", listed_by="get_workflow_run_trace"),
        }
        return await ctx.api.get(route("/api/v1/workflows/runs/{run_id}/trace/captures/{capture_id}", record))
    return await ctx.api.get(
        route("/api/v1/workflows/runs/{run_id}/trace", _listed_run(args)),
        **{key: args.get(key) for key in ("step_id", "cursor", "limit", "calls_limit")},
    )


async def cancel_workflow_run(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.post(route("/api/v1/workflows/runs/{run_id}/cancel", _listed_run(args)))


async def pause_workflow_run(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.post(route("/api/v1/workflows/runs/{run_id}/pause", _listed_run(args)))


async def resume_workflow_run(ctx: ToolContext, args: dict) -> Any:
    body = {"expected_step_id": args["expected_step_id"]} if args.get("expected_step_id") else {}
    return await ctx.api.post(route("/api/v1/workflows/runs/{run_id}/resume", _listed_run(args)), body)


_SKILL_FIELDS = ("name", "display_name", "description", "system_prompt", "slug", "tools",
                 "input_schema", "output_format", "category", "tags", "version", "config",
                 "type", "scripts", "requirements", "extra_files", "workspace_id", "visibility")


async def upsert_skill(ctx: ToolContext, args: dict) -> Any:
    skill_id = args.get("skill_id")
    body = {key: args[key] for key in _SKILL_FIELDS if key in args}
    if skill_id:
        body.pop("workspace_id", None)
        if args.get("expected_edit_version") is not None:
            body["expected_edit_version"] = args["expected_edit_version"]
        return await ctx.api.put(route("/api/v1/skills/{skill_id}", args), body)
    require(args, "name")
    require(args, "system_prompt")
    return await ctx.api.post(route("/api/v1/skills"), body)


async def create_upload(ctx: ToolContext, args: dict) -> Any:
    filename = str(require(args, "filename"))[:255]
    slot = await transfers.create(
        kind=transfers.UPLOAD, user_id=ctx.user_id, entity_id=ctx.entity_id,
        filename=filename, content_type=args.get("content_type") or "application/octet-stream",
    )
    url = ctx.transfer_url(slot.id)
    return {
        "upload_id": slot.id,
        "upload_url": url,
        "command": f"curl -sS --fail -X PUT --data-binary @{_shell_quote(filename)} {_shell_quote(url)}",
        "expires_in_seconds": transfers.TRANSFER_TTL_SECONDS,
        "max_bytes": transfers.MAX_TRANSFER_BYTES,
    }


_STAT_FIELDS = ("name", "description", "unit", "window", "collector_type", "collector_config",
                "collection_cadence", "freshness_limit_seconds", "goal_eligible", "value_limit")
_STAT_CREATE_ONLY_FIELDS = ("library_key", "key", "value_type")


async def list_stats(ctx: ToolContext, args: dict) -> Any:
    stats = await ctx.api.get(route(_WS + "/{workspace_id}/stats", args))
    templates = await ctx.api.get(route(_WS + "/stats/assessment-templates"))
    return {"items": stats.get("items"), "assessment_templates": templates.get("items")}


async def get_workspace_flow_quality(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.get(route(_WS + "/{workspace_id}/flow-quality", args),
                             **({"days": args["days"]} if args.get("days") else {}))


async def get_workspace_database(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.get(route(_WS + "/{workspace_id}/database", args))


async def create_workspace_database(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.post(route(_WS + "/{workspace_id}/database", args))


async def apply_workspace_database_migrations(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.post(route(_WS + "/{workspace_id}/database/migrations", args), {"migrations": require(args, "migrations")})


async def revert_workspace_database(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.post(route(_WS + "/{workspace_id}/database/revert", args), {"version": require(args, "version")})


async def read_workspace_database_table(ctx: ToolContext, args: dict) -> Any:
    params = {key: args[key] for key in ("limit", "offset") if args.get(key) is not None}
    return await ctx.api.get(route(_WS + "/{workspace_id}/database/tables/{table:name}/rows", args), **params)


async def query_workspace_database(ctx: ToolContext, args: dict) -> Any:
    body = {"sql": require(args, "sql"), **{key: args[key] for key in ("params", "limit") if args.get(key) is not None}}
    return await ctx.api.post(route(_WS + "/{workspace_id}/database/query", args), body)


async def get_workspace_service(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.get(route(_WS + "/{workspace_id}/service", args))


async def release_workspace_service(ctx: ToolContext, args: dict) -> Any:
    body = {"service": require(args, "service"), **({"note": args["note"]} if args.get("note") else {})}
    return await ctx.api.post(route(_WS + "/{workspace_id}/service/releases", args), body)


async def switch_workspace_service(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.post(route(_WS + "/{workspace_id}/service/switch", args), {"version": require(args, "version")})


async def call_workspace_service(ctx: ToolContext, args: dict) -> Any:
    body = {"endpoint": require(args, "endpoint"),
            **{key: args[key] for key in ("path_values", "query", "body") if args.get(key) is not None}}
    return await ctx.api.post(route(_WS + "/{workspace_id}/service/call", args), body)


async def read_workspace_service_log(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.get(route(_WS + "/{workspace_id}/service/log", args), **({"limit": args["limit"]} if args.get("limit") else {}))


async def build_workspace_server(ctx: ToolContext, args: dict) -> Any:
    body = {"source": require(args, "source"), **({"dockerfile": args["dockerfile"]} if args.get("dockerfile") else {}),
            **({"release": args["release"]} if isinstance(args.get("release"), dict) else {})}
    return await ctx.api.post(route(_WS + "/{workspace_id}/server/builds", args), body)


def _repository_link(args: dict) -> dict:
    return {"url": require(args, "url"), **{key: args[key] for key in ("branch", "path") if args.get(key) is not None}}


async def get_workspace_repository(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.get(route(_WS + "/{workspace_id}/repository", args))


async def inspect_workspace_repository(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.post(route(_WS + "/{workspace_id}/repository/inspect", args), _repository_link(args))


async def link_workspace_repository(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.put(route(_WS + "/{workspace_id}/repository", args), _repository_link(args))


async def set_workspace_repository_auto(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.patch(route(_WS + "/{workspace_id}/repository", args), {"auto": bool(require(args, "auto"))})


async def unlink_workspace_repository(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.request("DELETE", route(_WS + "/{workspace_id}/repository", args))


async def deploy_workspace_repository(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.post(route(_WS + "/{workspace_id}/repository/deploys", args),
                              {"sha": args["sha"]} if args.get("sha") else {})


async def rollback_workspace_repository(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.post(route(_WS + "/{workspace_id}/repository/deploys/{deploy_id}/rollback", args), {})


async def list_workspace_server_builds(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.get(route(_WS + "/{workspace_id}/server/builds", args),
                             **({"limit": args["limit"]} if args.get("limit") else {}))


async def get_workspace_server_build(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.get(route(_WS + "/{workspace_id}/server/builds/{build_id}", args))


async def get_workspace_server(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.get(route(_WS + "/{workspace_id}/server", args))


async def release_workspace_server(ctx: ToolContext, args: dict) -> Any:
    keys = ("port", "health_path", "migrate_command", "outbound", "scenarios", "memory", "cpus", "models", "env_from",
            "note")
    body = {"build_id": require(args, "build_id"), **{k: args[k] for k in keys if args.get(k) is not None}}
    return await ctx.api.post(route(_WS + "/{workspace_id}/server/releases", args), body)


async def switch_workspace_server(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.post(route(_WS + "/{workspace_id}/server/switch", args), {"version": require(args, "version")})


async def set_workspace_server_env(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.put(route(_WS + "/{workspace_id}/server/env", args), {"values": require(args, "values")})


async def set_workspace_server_entry(ctx: ToolContext, args: dict) -> Any:
    body = {key: args[key] for key in ("access", "online", "custom_domain") if key in args}
    return await ctx.api.put(route(_WS + "/{workspace_id}/server/entry", args), body)


async def check_workspace_server_domain(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.post(route(_WS + "/{workspace_id}/server/entry/domain-check", args), {})


async def try_workspace_server(ctx: ToolContext, args: dict) -> Any:
    body = {"method": args.get("method") or "GET", "path": args.get("path") or "/",
            **({"body": args["body"]} if "body" in args else {})}
    return await ctx.api.post(route(_WS + "/{workspace_id}/server/try", args), body)


async def read_workspace_server_log(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.get(route(_WS + "/{workspace_id}/server/logs", args),
                             **({"tail": args["limit"]} if args.get("limit") else {}))


async def list_workspace_rehearsals(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.get(route(_WS + "/{workspace_id}/rehearsals", args), **({"limit": args["limit"]} if args.get("limit") else {}))


async def rehearse_workspace_change(ctx: ToolContext, args: dict) -> Any:
    body = {key: args[key] for key in ("migrations", "service") if args.get(key)}
    return await ctx.api.post(route(_WS + "/{workspace_id}/rehearsals", args), body)


async def upsert_stat(ctx: ToolContext, args: dict) -> Any:
    stat_id = args.get("stat_id")
    body = {key: args[key] for key in _STAT_FIELDS if key in args}
    if stat_id:
        extra = [key for key in _STAT_CREATE_ONLY_FIELDS if key in args]
        if extra:
            raise ToolError(f"{', '.join(extra)} can only be set when creating a stat")
        if "status" in args:
            body["status"] = args["status"]
        return await ctx.api.patch(route(_WS + "/{workspace_id}/stats/{stat_id}", args), body)
    if "status" in args:
        raise ToolError("'status' only applies to an existing stat; pass stat_id")
    body.update({key: args[key] for key in _STAT_CREATE_ONLY_FIELDS if key in args})
    if not body.get("library_key"):
        require(args, "key")
        require(args, "name")
    return await ctx.api.post(route(_WS + "/{workspace_id}/stats", args), body)


async def add_assessed_metrics(ctx: ToolContext, args: dict) -> Any:
    body = {"templates": require(args, "templates"),
            **{key: args[key] for key in ("service_key", "cadence") if key in args}}
    return await ctx.api.post(route(_WS + "/{workspace_id}/stats/assessed-metrics", args), body)


def _shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


async def add_knowledge_document(ctx: ToolContext, args: dict) -> Any:
    require(args, "workspace_id")
    content = args.get("content")
    upload_id = args.get("upload_id")
    if (content is None) == (upload_id is None):
        raise ToolError("pass exactly one of 'content' (text) or 'upload_id' (from create_upload)")
    if upload_id:
        try:
            upload = await transfers.load_upload_for(upload_id, user_id=ctx.user_id, entity_id=ctx.entity_id)
        except ValueError as e:
            raise ToolError(str(e)) from None
        filename = args.get("filename") or upload.filename
        data, content_type = upload.data, upload.content_type
    else:
        filename = require(args, "filename")
        data, content_type = str(content).encode("utf-8"), "text/markdown"
    folder_id = args.get("folder_id")
    if not folder_id:
        workspace = await ctx.api.get(route(_WS + "/{workspace_id}", args))
        folder_id = workspace.get("artifact_folder_id")
        if not folder_id:
            raise ToolError("this Workspace has no Knowledge folder yet; pass folder_id")
    document = await ctx.api.request(
        "POST", route("/api/v1/documents/upload"),
        params={"folder_id": folder_id},
        files={"file": (filename, data, content_type)},
    )
    return {key: document.get(key) for key in ("id", "name", "folder_id", "file_type", "size", "status")
            if isinstance(document, dict)}


_WORKSPACE_ID = string("Workspace id (from list_workspaces).")
_MIGRATIONS = {"type": "array", "minItems": 1, "items": {"type": "object", "properties": {"version": {"type": "integer", "minimum": 1}, "name": {"type": "string"}, "up_sql": {"type": "string"}, "down_sql": {"type": "string"}}, "required": ["version", "name", "up_sql", "down_sql"]},
               "description": "All structure changes, in order from version 1."}
_SERVICE = {"type": "object", "properties": {
    "files": {"type": "object", "description": "File name -> text. Must include handlers.py; manor_service.py, manor_call.py, service.json and requirements.txt are Manor's."},
    "requirements": {"type": "array", "items": {"type": "string"}, "description": "Pinned packages, name==version."},
    "endpoints": {"type": "array", "items": {"type": "object", "properties": {
        "name": {"type": "string"},
        "method": {"type": "string", "enum": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
        "path": {"type": "string"},
        "effect": {"type": "string", "enum": ["read", "write", "external"]},
        "summary": {"type": "string"}},
        "required": ["name", "method", "path", "effect", "summary"]}},
    "scenarios": {"type": "array", "description": "Acceptance checks a rehearsal runs in order on a copy of the data before the release may take over.", "items": {"type": "object", "properties": {
        "name": {"type": "string"}, "endpoint": {"type": "string"}, "path_values": {"type": "object"},
        "query": {"type": "object"}, "body": {}, "expect_status": {"type": "integer"},
        "expect_body": {"type": "object", "description": "Fields the JSON answer must hold with exactly these values."},
        "on_install": {"type": "boolean", "description": "Also holds on an empty database: run it when a Blueprint carrying this service is installed. Leave unset for checks that need existing rows."}},
        "required": ["name", "endpoint", "expect_status"]}},
    "outbound": {"type": "array", "maxItems": 20, "items": {"type": "string"}, "description": "The only internet domains the service may reach over HTTP(S), e.g. api.stripe.com or *.feishu.cn. Everything else, and Manor's own network, is refused. Leave out when the service calls nothing outside."}},
    "required": ["files", "endpoints"]}
_DRAFT_ID = string("Operation draft id returned by a Workspace stage tool.")

TOOLS = [
    Tool("dismiss_workspace_app_project", "Cancel and remove an App project",
         "Stop unfinished work for an explicitly dismissible project card or child item and remove it from the App list. "
         "Requires Workspace management authority. Keeps execution history and already published external content. "
         "For a whole card, configure context.dismiss. For one child item, configure the progress block's dismiss "
         "and pass block and context_id together (the parent card's project id). Only that child's work stops; "
         "other items remain. A configured completed dismissal archives delivered items as ended, retaining receipts. "
         "With remove_empty_context, removing the final visible child also stops and removes its parent card "
         "and returns removed_context_id. Cards can also be removed when empty or when their run already stopped; "
         "active descendants still stop. Sources exclude cancelled, and completed dismissal also excludes ended. Repeating is safe.",
         dismiss_app_project, properties={"workspace_id": _WORKSPACE_ID,
             "component_key": {"type": "string"}, "project_id": {"type": "string"},
             "block": string("Progress block key for individual related-project removal."),
             "context_id": string("Parent card project id; required with block.")},
         required=("workspace_id", "component_key", "project_id"), destructive=True, idempotent=True),
    Tool("whoami", "Who am I", "The signed-in Manor user, their current team (entity) and role; "
         "workspace_id is set when this access key reaches only that one Workspace.",
         whoami, read_only=True, idempotent=True),
    Tool("list_workspaces", "List Workspaces",
         "Workspaces in the current team that this user can read.",
         list_workspaces, read_only=True, idempotent=True),
    Tool("get_workspace", "Get Workspace",
         "One Workspace: its configuration and operating model, plus optional sections "
         "(app_view = the customer-facing App, agents = agent/service mappings, "
         "operation_state = the editable configuration that operation patches change).",
         get_workspace,
         properties={"workspace_id": _WORKSPACE_ID, "include": {
             "type": "array", "items": {"enum": ["app_view", "agents", "operation_state"]},
             "description": "Extra sections; default [\"app_view\"]."}},
         required=("workspace_id",), read_only=True, idempotent=True),
    Tool("describe_workspace_operations", "Describe Workspace operations",
         "Optional reference listing the operations, descriptions and schemas already published "
         "as individual stage_workspace_* tools. This read-only reference enables no additional operations.",
         describe_operations, read_only=True, idempotent=True),
    Tool("stage_workspace_change", "Stage Workspace change",
         "Batch the explicitly enumerated Workspace configuration operations into one draft, or append "
         "them to an open draft. These same operations each have an individual stage_workspace_* tool. "
         "Return validation, diff and review_fingerprint; live configuration is unchanged until the reviewed "
         "draft is committed with apply_workspace_change. An empty patches list refreshes an open draft's review. Disconnected integration bindings may be staged with integration_pending_connection warnings; their work waits for connection.",
         stage_change,
         properties={"workspace_id": _WORKSPACE_ID,
                     "patches": {"type": "array", "items": _PATCH_SCHEMA,
                                 "description": "Explicitly typed public operation patches, applied in order to this draft."},
                     "draft_id": string("Add to this open draft instead of starting a new one.")},
         required=("workspace_id", "patches")),
    Tool("get_workspace_app_audience", "Get Workspace App audience",
         "Who a Workspace's App page could be for, to ask the customer before designing it: the Workspace's "
         "purpose, its people (Workspace role, declared roles, whether they approve), the roles its work names, "
         "approval rules, requests waiting on a person, its projects by stage with the fields they actually fill, "
         "which App entries people start and what they keep asking for in Workspace chat, and the current page. "
         "Requires management access to this Workspace.",
         app_view_audience, properties={"workspace_id": _WORKSPACE_ID},
         required=("workspace_id",), read_only=True, idempotent=True),
    Tool("design_workspace_app_view", "Design Workspace App page",
         "Command Manor's App design sub-agent to design the Workspace's App page from what it runs (Workflows, "
         "services, Agents, Stats, Automations) and who uses it, using the App module schematic and recipes: entries, "
         "card actions such as Make this episode and Remake, data views and sections. Pass audience (who the page is "
         "for and what they act on first, chosen with get_workspace_app_audience) so its first screen serves that "
         "person. Returns the checked candidate, its recipes, design notes, self_check (see "
         "test_workspace_app_view) and page_shot (the page drawn at a phone's and a desktop's width and looked at: "
         "words the page wrote that are cut off or squeezed were sent back to the designer, any left are in "
         "warnings; platform lists what only Manor can fix, such as tinted cards, unreadable text or a part past "
         "the edge; limits says when it could not be drawn), staged as an app_view.update draft with validation, diff and review_fingerprint. "
         "A design takes one to a few minutes: this waits up to wait_seconds, then returns status working and a "
         "design_id while the design goes on; read it with get_workspace_app_design, and never call this again "
         "meanwhile, which would design twice. "
         "Nothing changes until apply_workspace_change commits it; to send it back call again with feedback and "
         "its draft_id: the designer revises that draft's page, and the earlier draft is discarded. Requires management access to this Workspace; "
         "a collaborator may design only within their live-granted Workspace. Runs a model using the "
         "deployment's configured provider and billing policy.",
         design_app_view,
         properties={"workspace_id": _WORKSPACE_ID,
                     "brief": string("What the person wants to do from the App, in their words.", maxLength=4000),
                     "feedback": string("Why the last design was sent back and what to change.", maxLength=4000),
                     "draft_id": string("The earlier design draft this one replaces."),
                     "audience": string("Who the page is for and what they act on first, as the customer chose it.",
                                        maxLength=1000),
                     "wait_seconds": {"type": "number", "minimum": 0, "maximum": _MAX_DESIGN_WAIT_SECONDS,
                                      "default": _DEFAULT_DESIGN_WAIT_SECONDS,
                                      "description": "How long to wait for the design before returning status working."}},
         required=("workspace_id", "brief")),
    Tool("get_workspace_app_design", "Get Workspace App design",
         "Read an App design that design_workspace_app_view returned as working: status working (call again "
         "shortly), done (the same result design_workspace_app_view returns, with draft_id and review_fingerprint), "
         "failed (why, with the designer's notes) or stopped (cut off; design again). Designs are kept for an hour "
         "and only for the person who started them.",
         get_app_design,
         properties={"workspace_id": _WORKSPACE_ID,
                     "design_id": string("design_id from design_workspace_app_view.")},
         required=("workspace_id", "design_id"), read_only=True, idempotent=True),
    Tool("test_workspace_app_view", "Test Workspace App page",
         "Self-check a Workspace's App page, saved or as an open draft stages it (draft_id). A plan generated from "
         "the page and what the Workspace runs lists every entry, data view, block, context, section and source and "
         "what each must satisfy. It reports the App design checks, then reads every view through the App read routes "
         "as you, failing a view whose cards would show people an unfilled template, an id, an internal key or raw "
         "data. A project type the Workspace has no record of yet is read against sample records built from its "
         "Flows' schema (listed in sampled; never saved), so a new page is read the way its first record will be. "
         "A list block that shows none of the records its source holds is reported in warnings. "
         "Read-only: it proves reads work, not that clicking works, so nothing is clicked, started or approved. "
         "A row is passed, failed (its message says which view, why and how to fix it), no_data (nothing to read "
         "yet, which is not a failure) or not_run. Requires management access to this Workspace.",
         test_app_view,
         properties={"workspace_id": _WORKSPACE_ID, "draft_id": string("An open draft whose page to test.")},
         required=("workspace_id",), read_only=True, idempotent=True),
    Tool("apply_workspace_change", "Apply Workspace change",
         "Atomically commit the exact reviewed draft containing only the individually published Workspace "
         "operations. Pass its latest review_fingerprint after reviewing the validation and diff with the user. "
         "May replace configuration, remove bindings or rules, change budgets, start schedules, or create tasks "
         "as explicitly shown in that draft. A changed draft is rejected before any effects. If someone else "
         "changed the Workspace since the draft was staged, the draft's own changes are applied on top of theirs; "
         "only when both changed the same setting is it rejected, naming those settings. pending_connections names newly bound integrations whose account setup still blocks their work.",
         apply_change, properties={"workspace_id": _WORKSPACE_ID, "draft_id": _DRAFT_ID,
                                  "review_fingerprint": string("Fingerprint from the exact stage result reviewed by the user.",
                                                               pattern="^[0-9a-f]{64}$")},
         required=("workspace_id", "draft_id", "review_fingerprint"), destructive=True, open_world=True),
    Tool("discard_workspace_change", "Discard Workspace change",
         "Cancel a staged operation draft permanently; it can no longer be edited or applied. Live configuration stays unchanged.",
         discard_change, properties={"workspace_id": _WORKSPACE_ID, "draft_id": _DRAFT_ID},
         required=("workspace_id", "draft_id"), destructive=True, idempotent=True),
    Tool("list_workspace_changes", "List Workspace changes",
         "What changed in a Workspace's configuration, newest first. Each change names its target "
         "(workspace_operation = an applied Workspace change; workflow_definition, workflow_binding, skill, "
         "agent, scheduled_job, goal, agent_initiative, governance_policy; blueprint_release = a Blueprint "
         "update or its undo), the operation (create, update or delete), a one-line summary, who made it "
         "(actor, and source: where the change came from), when, and the changed field names. "
         "context.on_behalf_of_user_id is the person who approved a change the Strategist made. A Blueprint "
         "update and its undo share context.upgrade_id; the undo has reverts_change_id, and reverted_by on a "
         "change names the undo that has it undone now (null again once that undo was itself undone). "
         "include_content=true adds the before and after values, with credentials shown as hidden; change_id "
         "reads one change with its values. Shared Flows, Agents and Skills this Workspace runs are listed too. "
         "A Flow, Agent or Skill change you may not view (wherever it lives) has content_hidden=true: no "
         "values, a generic summary and no conversation, task or run ids. history_complete_since is when the "
         "full history starts: earlier changes may be missing; null means nothing in this Workspace has been "
         "logged yet, so no start is known. Pass next_cursor back unchanged as cursor for the next page. "
         "Needs management access to the Workspace.",
         list_workspace_changes,
         properties={
             "workspace_id": _WORKSPACE_ID,
             "change_id": string("Read just this change (an id from this list), with its before and after values."),
             "since": string("Changes at or after this time (ISO 8601).", format="date-time"),
             "until": string("Changes before this time (ISO 8601).", format="date-time"),
             "target_kind": {"type": "string", "enum": list(CHANGE_TARGET_KINDS),
                             "description": "Only changes to this kind of target."},
             "target_id": string("Only changes to this target id."),
             "source": {"type": "string", "enum": list(CHANGE_SOURCES),
                        "description": "Only changes from this source."},
             "include_content": boolean("Include each change's before and after values.", False),
             "cursor": string("next_cursor from the previous page."),
             "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
         },
         required=("workspace_id",), read_only=True, idempotent=True,
         available=_devops_enabled, workspace_refs=workspace_argument),
    Tool("revert_workspace_change", "Undo a Workspace change",
         "Undo one change from list_workspace_changes. The result's kind says what comes next. draft: a "
         "Workspace settings change comes back as an operation draft that puts the earlier settings back; show "
         "its diff and validation to the user, then apply it with apply_workspace_change and its "
         "review_fingerprint, or drop it with discard_workspace_change (non_revertible lists parts it leaves "
         "as they are). direct: a Flow, Skill, Agent, schedule, goal, Flow binding or Blueprint update; the "
         "first call is a dry run that changes nothing and returns preview and fingerprint; after the user "
         "agrees, call again with dry_run=false and that fingerprint (it confirms only that change), and the "
         "undo goes through the item's own route and checks. Undoing something that was added deletes it, "
         "unless it was changed since or is still in use. If an undo stops part way, the error's undone "
         "lists what was already put back; call again once the reason is sorted out and it finishes the "
         "rest. use_upgrade: go back to target_version with preview_workspace_upgrade and "
         "apply_workspace_upgrade. Refusals: 409 revert_conflict means it was changed again since "
         "(conflicts show before, after and current), no_changes that there is nothing left to undo, "
         "target_gone that the item is no longer there and TARGET_IN_USE that something still uses it; "
         "422 means it can't be undone this way: a deletion, approval and risk settings, credentials, or a "
         "part of a Blueprint update or installation (undo the update instead); 403 means you can't open "
         "that item or its route refused you. Undoing an undo puts the change back. Needs management "
         "access to the Workspace.",
         revert_workspace_change,
         properties={
             "workspace_id": _WORKSPACE_ID,
             "change_id": string("id of a change from list_workspace_changes."),
             "dry_run": boolean("For a direct undo, only preview it (default). A draft is always staged "
                                "for review, never applied here.", True),
             "fingerprint": string("fingerprint from the dry run, to confirm a direct undo.", maxLength=120),
         },
         required=("workspace_id", "change_id"), destructive=True,
         available=_devops_enabled, workspace_refs=workspace_argument),
    Tool("get_workspace_drift", "Check Workspace drift",
         "Whether a Workspace has moved away from the Blueprint release it runs. status: in_sync (it still "
         "matches), drifted (items lists what differs, each with a plain message), baseline_unknown or "
         "not_from_blueprint. baseline_unknown means there is nothing to compare with: that exact release "
         "can't be found, or part of it is private to someone else; reason says which, and the changes are "
         "still listed. The quick check covers the Workspace's Flows, Skills, Agents, schedules, goals and "
         "bindings and its own settings, approval rules and risk limits; it can't see edits to services' "
         "prompts and settings, Stats, custom fields, Knowledge packs and documents, or channels and setup "
         "requirements. deep=true runs the full comparison instead (slower, like an upgrade preview). "
         "changes_since_release lists who changed what since the release was put in place (since), newest "
         "first, without install and upgrade writes; changes_truncated is true when there were more than it "
         "lists. history_complete_since is when the change history starts. Check it before export_blueprint: "
         "drifted edits are what the export will carry. Needs management access to the Workspace.",
         get_workspace_drift,
         properties={
             "workspace_id": _WORKSPACE_ID,
             "deep": boolean("Run the full comparison, which also sees services' prompts and settings, Stats, "
                             "custom fields, Knowledge and channels.", False),
         },
         required=("workspace_id",), read_only=True, idempotent=True,
         available=_devops_enabled, workspace_refs=workspace_argument),
    Tool("upsert_workflow", "Create or update workflow",
         "Validate workflow steps and create (no workflow_id) or update a workflow. Invalid steps "
         "are never saved; dry_run=true only validates. Updating replaces supplied fields, including the steps graph. References use {{name}} or {{step_id.field}}, without inputs./steps. prefixes; an agent step returns the fields later steps read from it, but one with its own output_schema needs output_format json and must list every field read. An approval wait's own id has no fields: its answer is {{<response_variable>.choice}} and .note. For editable final-post review, review must be exactly one variable reference; review_editable_fields lists editable string or string-array fields, and review_revision_field supplies the revise note. Other review fields remain immutable and the approved Workflow must consume that same variable. Agent config.expects declares required files/effects. workflow_project uses create, claim, get, list, lease_due, complete_lease, patch or delete (permanent: project_id, project_type, optional children [{project_type, parent_state_key}]; refused while another open run owns one); lease_due optionally takes project_id to claim only that due item, never another queue item; list_appends {path, key, items}, list_upserts and history_event apply only on a patch; list filters by stages (a list of stage names). "
         "workflow_action_grant with grant_type planned_action_v1 lets an approved plan item publish later without "
         "another card: create takes scope {version: 1, item_project_id, qa_workflow_id, window {not_before, not_after}, "
         "actions [{tool, account_id, max_calls, args_match}]} (or scopes, 1-50) and exactly one consent: approval_step_id "
         "(an approved wait in this run), consent_message_id (the run starter's own chat message: at most 24 hours old, "
         "3 items, 7 days ahead, used once) or standing_grant_id. The calls pass only while the item's qa_status is pass "
         "on the same content_sha256 checked by qa_workflow_id; TikTok posting is never covered. attach (project_id) puts "
         "the item's live grant on the run; find_standing returns {grant_id, active}; grant_type "
         "planned_action_standing_v1 with approval_step_id and accounts creates a 90-day standing consent; revoke takes grant_id. "
         "Patching a project's current_stage to ended or cancelled stops its owned schedules and blocks their Run now; "
         "the project and job history remain. completed may retain scheduled follow-up work. "
         "A workflow that makes something (a video scene by scene, a song, slides) can declare config.production "
         "on its trigger step so its runs show as stages, units and the finished result: {media: video|audio|image "
         "(default video; what the run makes and how its result plays), unit: {name}, "
         "units_from: dotted path to the planned "
         "units in run variables, final_from: dotted path to the finished file ({document_id}), "
         "unit_fields: {id, title, duration}, lanes: [{key, label, from}], stages: "
         "[{label, steps: [step ids], counts_units, weight, reused_when}] (reused_when: a condition on run variables; while it holds, a revision keeps that stage and its progress counts it done), "
         "revise: {from_step, notes_input, versions_input, context_inputs} "
         "(a finished result can be changed: its next version starts again from from_step with the person's notes "
         "and chosen unit versions in those declared run inputs; earlier versions are kept). context_inputs "
         "optionally maps declared input/variable names to previous result variable names, carrying only those "
         "values from the finished run. Declare targets in variables or hidden run_inputs; __ runtime fields "
         "and the notes/version input names are forbidden}. "
         "Attach a saved workflow with stage_workspace_workflow_binding_attach, then review and apply the draft. "
         "When updating, pass expected_version (the workflow's version from your last read or save): if anyone "
         "saved it since, nothing is saved and the call fails with workflow.error.edited_elsewhere; read it "
         "again and reapply your change.",
         upsert_workflow,
         properties={"workflow_id": string("Update this workflow; omit to create."),
                     "expected_version": {"type": "integer", "minimum": 1,
                                          "description": "Update only if the workflow is still at this version."},
                     "name": string("Workflow name (required to create)."),
                     "description": string("What the workflow does."),
                     "steps": {"type": "array", "items": obj("Workflow step"),
                               "description": "Workflow graph steps (required to create). Wait config.attention_context optionally binds subject_title and subject_subtitle as text/templates for the reviewed object. review_title remains the action; request time is host-owned. These fields pass through the existing graph unchanged."},
                     "trigger_type": string("manual, schedule, webhook, event …"),
                     "trigger_config": obj("Trigger configuration."),
                     "variables": {"type": "array", "items": obj("Run input variable")},
                     "workspace_id": string("Own the workflow by this Workspace (create only)."),
                     "category": string("Category label."),
                     "tags": {"type": "array", "items": {"type": "string"}},
                     "dry_run": boolean("Only validate the steps.", False)}, destructive=True),
    Tool("run_workflow", "Run workflow",
         "Execute a workflow with run inputs. Its configured steps may modify data, spend credits, send messages "
         "or call external services; this is not a dry run. wait=true (default) runs to completion or its first pause; "
         "wait=false starts it on a worker and returns at once.",
         run_workflow,
         properties={"workflow_id": string("Workflow id."),
                     "variables": obj("Run input values by variable name; an input that picks several "
                                      "records takes a list of the ids list_run_input_choices gives."),
                     "trigger_data": obj("Trigger payload, for event/webhook workflows."),
                     "wait": boolean("Wait for the result; false starts it on a worker and returns at once.", True),
                     "capture": string("full keeps a record of every tool call and model round for 7 days, to read "
                                       "with get_workflow_run_trace (developer accounts, where full records can "
                                       "be stored). summary (default) keeps none.", enum=["summary", "full"])},
         required=("workflow_id",), destructive=True, open_world=True),
    Tool("list_run_input_choices", "List run input choices",
         "The records a picker run input currently offers, as {value, label, description}: Ledger record "
         "keys for record_select, Workspace record (project) ids for workflow_project_select. Pass the "
         "values (never labels) to run_workflow: one value for a string input, a list of values for an "
         "array input that picks several. A run with a value the input does not offer is rejected.",
         list_run_input_choices,
         properties={"workflow_id": string("Workflow id."),
                     "input_key": string("The run input's key."),
                     "workspace_id": string("Workspace the run belongs to.")},
         required=("workflow_id", "input_key", "workspace_id"), read_only=True, idempotent=True),
    Tool("list_workspace_flows", "List Workspace Flows",
         "The Flows attached to a Workspace: binding_id, workflow_id, name, Blueprint slug, trigger, enabled, "
         "status and the binding's variables (file paths and limits the Flow reads). Pass workflow_id to "
         "get_workflow before changing a Flow with upsert_workflow.",
         list_workspace_flows, properties={"workspace_id": _WORKSPACE_ID},
         required=("workspace_id",), read_only=True, idempotent=True),
    Tool("get_workflow", "Get workflow",
         "One workflow definition as it runs: steps, variables, trigger and version. Change it by sending the "
         "edited steps to upsert_workflow with expected_version set to this version.",
         get_workflow, properties={"workflow_id": string("Workflow id (from list_workspace_flows).")},
         required=("workflow_id",), read_only=True, idempotent=True),
    Tool("get_workflow_run", "Get workflow run",
         "A workflow run's status, step results, errors and pending approvals. With detail=true, "
         "variables.__result includes its delivered workflow-file-collection/v1 manifest when present. "
         "Completed, verified collections offer a ZIP download on the App's result cards; each Document "
         "still requires normal read access. Read the shown edition's run_id, not a newer failed retry.",
         get_workflow_run,
         properties={"run_id": string("Run id from run_workflow."),
                     "detail": boolean("Include per-step detail.", True)},
         required=("run_id",), read_only=True, idempotent=True),
    Tool("retry_workflow_run", "Retry workflow run",
         "Start a new attempt of a failed or cancelled run from its checkpoint (the run's own retry point, "
         "or from_step_id). Results of earlier steps are reused, except a step edited since its result was "
         "made (a Workflow edit or Blueprint upgrade): it runs again, with everything after it, unless "
         "that would repeat a step that already acted outside Manor. "
         "When the deliverable was already made outside the run and saved as Knowledge "
         "Documents, pass supplied_output {step_id, output, document_ids, note}: output must match that "
         "step's output_schema and name each document id; the step does not run again and every step after "
         "it, its QA and reviews included, runs as usual. Steps after the checkpoint may modify data, spend "
         "credits, send messages or call external services.",
         retry_workflow_run,
         properties={"run_id": string("The failed or cancelled run."),
                     "from_step_id": string("Checkpoint step to resume at (optional)."),
                     "variables": obj("Changed run inputs (not with supplied_output)."),
                     "supplied_output": {
                         "type": "object",
                         "description": "Finished work that stands in for one step's result.",
                         "properties": {
                             "step_id": string("The producing step; it must declare an output_schema."),
                             "output": obj("The step's result, matching its output_schema."),
                             "document_ids": {"type": "array", "items": {"type": "string"},
                                              "description": "Knowledge Documents in the run's Workspace holding the work."},
                             "note": string("How the work was made, for the run's audit."),
                         },
                         "required": ["step_id", "output", "document_ids"],
                     },
                     "execute": boolean("Queue the new attempt now.", True)},
         required=("run_id",), destructive=True, open_world=True),
    Tool("revise_workflow_result", "Revise workflow result",
         "Make the next version of a finished run's result, as the App's Request changes does. The run's "
         "Workflow must declare production.revise, and only the latest finished version can be changed. The "
         "new version starts again from the step revise names, with the notes (and picked unit versions when "
         "the Workflow takes them); the earlier version is kept. Its steps may spend credits, send messages "
         "or call external services.",
         revise_workflow_result,
         properties={"run_id": string("The finished run whose result should change (its latest version)."),
                     "notes": string("What should change."),
                     "unit_versions": {"type": "object", "additionalProperties": {"type": "string"},
                                       "description": "Version (media job id) to use per unit id, when the "
                                                      "Workflow declares versions_input."}},
         required=("run_id", "notes"), destructive=True, open_world=True),
    Tool("list_workflow_runs", "List workflow runs",
         "Runs newest first, without their step detail or spend: filter by Workspace, workflow, binding, one or "
         "more statuses and a created-at window. Pass next_cursor back as cursor for the next page. Test runs and "
         "child runs are left out unless include_test or include_nested is true.",
         list_workflow_runs,
         properties={"workspace_id": string("Workspace id."), "workflow_id": string("Workflow id."),
                     "binding_id": string("Workflow binding id."),
                     "status": {"type": "array", "items": {"type": "string", "enum": _RUN_STATUSES},
                                "description": "Run statuses to include."},
                     "since": string("Created at or after (ISO 8601).", format="date-time"),
                     "until": string("Created at or before (ISO 8601).", format="date-time"),
                     "cursor": string("next_cursor from the previous page."),
                     "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                     "include_test": boolean("Include test runs.", False),
                     "include_nested": boolean("Include sub-workflow and foreach child runs.", False)},
         read_only=True, idempotent=True, available=_devops_enabled),
    Tool("get_workflow_run_trace", "Get workflow run trace",
         "What a run did step by step: each step's status, input and output summaries and error, the model calls it "
         "made (model, tokens, credits, time) and its tool calls (name, redacted arguments, outcome, error, time). "
         "Use it to find the step and call that failed before retry_workflow_run. Child runs are listed by id; read "
         "their own trace. A step with more calls than calls_limit says so; page it with step_id and cursor. "
         "For a run started with capture full, a call's capture_id opens its full record (can be large).",
         get_workflow_run_trace,
         properties={"run_id": string("Run id."), "step_id": string("Only this step, to page its calls."),
                     "capture_id": string("Open this call's full record instead of the trace."),
                     "cursor": string("next_cursor from the previous page."),
                     "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                     "calls_limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100}},
         required=("run_id",), read_only=True, idempotent=True, available=_devops_enabled),
    Tool("cancel_workflow_run", "Cancel workflow run",
         "Stop a run now. It stops the newest version of this run's family, so cancelling an earlier version can "
         "stop a revision made from it. A cancelled run cannot continue or be undone; start it again with "
         "retry_workflow_run.",
         cancel_workflow_run,
         properties={"run_id": string("Run id.")},
         required=("run_id",), destructive=True, idempotent=True, available=_devops_enabled),
    Tool("pause_workflow_run", "Pause workflow run",
         "Ask a running run to pause. It finishes the step it is on and pauses before the next one; "
         "resume_workflow_run continues it.",
         pause_workflow_run,
         properties={"run_id": string("Run id.")},
         required=("run_id",), available=_devops_enabled),
    Tool("resume_workflow_run", "Resume workflow run",
         "Continue a run that was paused with pause_workflow_run or in Manor. A run waiting for a person's approval "
         "or input cannot be resumed here: that person answers it in Manor. Its next steps may spend credits, send "
         "messages or call external services.",
         resume_workflow_run,
         properties={"run_id": string("Run id."),
                     "expected_step_id": string("Resume only if the run is still paused at this step.")},
         required=("run_id",), destructive=True, open_world=True, available=_devops_enabled),
    Tool("upsert_skill", "Create or update skill",
         "Create (no skill_id) or update a Skill: system_prompt, tools, input schema and bundled "
         "files. On update, 'scripts' and 'extra_files' replace the whole file set; files you leave "
         "out are deleted. When updating, pass expected_edit_version (edit_version from your last read "
         "or save): if anyone saved the Skill since, nothing is saved and the call fails with "
         "skill.error.edited_elsewhere.",
         upsert_skill,
         properties={"skill_id": string("Update this skill; omit to create."),
                     "expected_edit_version": {"type": "integer", "minimum": 1,
                                               "description": "Update only if the Skill is still at this edit_version."},
                     "name": string("Skill name (required to create)."),
                     "display_name": string("Display name."),
                     "description": string("When an agent should use the skill."),
                     "system_prompt": string("The skill's instructions (required to create)."),
                     "tools": {"type": "array", "items": {"type": "string"}},
                     "input_schema": obj("JSON schema of the skill's inputs."),
                     "scripts": obj("Script files by relative path → content."),
                     "extra_files": obj("Reference files by relative path → content."),
                     "requirements": {"type": "array", "items": {"type": "string"}},
                     "workspace_id": string("Own the skill by this Workspace (create only)."),
                     "visibility": string("Visibility, e.g. private or entity.")},
         destructive=True),
    Tool("list_stats", "List Workspace Stats",
         "A Workspace's Stats (metrics) with collector, current value, freshness and, for agent_review "
         "Stats, the assessment Workflow's runtime phase (configuration_error means the Stat's "
         "workflow_slug matches no single attached Workflow with one schedule). Also lists the "
         "assessment templates add_assessed_metrics accepts.",
         list_stats, properties={"workspace_id": _WORKSPACE_ID},
         required=("workspace_id",), read_only=True, idempotent=True),
    Tool("get_workspace_flow_quality", "Get Workspace Flow quality",
         "How the Workspace's Flows did on their own over the last `days` (default 30): per Flow and for the "
         "Workspace, unattended_rate (completed with nobody stepping in, over completed + failed), revision_rate "
         "(work a person turned down or sent back, over runs a person reviewed) and cost_median / cost_p90 "
         "(credits per run). Each carries the limits set on these numbers (Stats from library "
         "workspace.flows.* with value_limit; collector_config.workflow_slug names the Flow) and whether each is "
         "kept. Hard-rule breaches are not measured: approvals and code prevent them. Use it to agree baselines "
         "before setting limits, and to check a Workspace against them.",
         get_workspace_flow_quality,
         properties={"workspace_id": _WORKSPACE_ID,
                     "days": {"type": "integer", "minimum": 1, "maximum": 90, "description": "Window (default 30)."}},
         required=("workspace_id",), read_only=True, idempotent=True),
    Tool("get_workspace_database", "Get Workspace database",
         "Whether the Workspace has its own database, and if so its tables (columns, row counts), its "
         "structure version and the structure changes applied so far. A Workspace's own database holds "
         "its business records (orders, bookings, sign-ups) where no other Workspace can reach them.",
         get_workspace_database, properties={"workspace_id": _WORKSPACE_ID},
         required=("workspace_id",), read_only=True, idempotent=True),
    Tool("create_workspace_database", "Create Workspace database",
         "Give the Workspace its own, empty database. Calling it again changes nothing. Add tables "
         "afterwards with apply_workspace_database_migrations. Comes with the Pro plan and above "
         "(code plan_required otherwise).",
         create_workspace_database, properties={"workspace_id": _WORKSPACE_ID},
         required=("workspace_id",), idempotent=True),
    Tool("apply_workspace_database_migrations", "Apply Workspace database structure changes",
         "Bring the Workspace database's structure up to date. New changes are first rehearsed on a copy of "
         "the data with the Workspace's service running on it (its scenarios and recent real reads); a failure "
         "returns `rehearsal_failed` with the steps and changes nothing. Pass EVERY structure change from the first "
         "one, numbered 1, 2, 3 … with none missing; the ones not yet applied run together, all or none. "
         "Each change needs up_sql and the down_sql that undoes it, in PostgreSQL, with unqualified table "
         "names. A change that has already run cannot be edited: add a new one. Keep the list in the "
         "Workspace's source tree so every deploy sends the same history.",
         apply_workspace_database_migrations,
         properties={"workspace_id": _WORKSPACE_ID,
                     "migrations": _MIGRATIONS},
         required=("workspace_id", "migrations"), idempotent=True),
    Tool("revert_workspace_database", "Undo Workspace database structure changes",
         "Undo every structure change after `version`, newest first, by running each one's down_sql in one "
         "transaction. Rows in tables or columns the undone changes created are lost. version 0 undoes all.",
         revert_workspace_database,
         properties={"workspace_id": _WORKSPACE_ID,
                     "version": {"type": "integer", "minimum": 0, "description": "The structure version to go back to."}},
         required=("workspace_id", "version"), destructive=True),
    Tool("read_workspace_database_table", "Read Workspace database table",
         "One page of a table in the Workspace's own database, read-only.",
         read_workspace_database_table,
         properties={"workspace_id": _WORKSPACE_ID, "table": string("Table name from get_workspace_database."),
                     "limit": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Rows per page (default 50)."},
                     "offset": {"type": "integer", "minimum": 0, "description": "Rows to skip (default 0)."}},
         required=("workspace_id", "table"), read_only=True, idempotent=True),
    Tool("query_workspace_database", "Query Workspace database",
         "Run one read-only PostgreSQL statement against the Workspace's own database. It cannot change "
         "anything. Use $1, $2 … placeholders with `params`. Not available to an external collaborator "
         "on a customer's Workspace.",
         query_workspace_database,
         properties={"workspace_id": _WORKSPACE_ID, "sql": string("One SELECT statement."),
                     "params": {"type": "array", "items": {}, "description": "Values for the placeholders, in order."},
                     "limit": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Most rows to return (default 100)."}},
         required=("workspace_id", "sql"), read_only=True, idempotent=True),
    Tool("get_workspace_service", "Get Workspace service",
         "The Workspace's own backend service: running version, whether it is awake, its declared endpoints "
         "(each read / write / external), files, requirements and every release on record.",
         get_workspace_service, properties={"workspace_id": _WORKSPACE_ID},
         required=("workspace_id",), read_only=True, idempotent=True),
    Tool("release_workspace_service", "Release Workspace service",
         "Release a new version of the Workspace's own service (needs its own database first; Pro plan and "
         "above). handlers.py "
         "imports `from manor_service import app, HTTPError` and registers each endpoint with "
         "@app.endpoint(name, method, path, effect=...); the registered endpoints must match `endpoints` "
         "exactly. Inside a handler: `with app.tx() as cur:` for one transaction on the Workspace's own "
         "tables (rows only; structure comes from apply_workspace_database_migrations), and "
         "`app.once(cur, key, fn)` to do a thing once per key. A GET endpoint must be `read`. The release is "
         "started and health-checked first and takes over only if healthy; otherwise nothing changes and the "
         "error's `log` says why. Before that it is rehearsed on a copy of the Workspace's data: its `scenarios` "
         "run in order, then recent real read requests are replayed; any failure returns `rehearsal_failed` with "
         "the steps and leaves the Workspace untouched. The same code again returns the release already running. "
         "Can take a minute or two.",
         release_workspace_service,
         properties={"workspace_id": _WORKSPACE_ID, "service": _SERVICE,
                     "note": string("What changed, for the release list.")},
         required=("workspace_id", "service")),
    Tool("switch_workspace_service", "Switch Workspace service release",
         "Go back (or forward) to a release on record. It is started and checked before it takes over.",
         switch_workspace_service,
         properties={"workspace_id": _WORKSPACE_ID,
                     "version": {"type": "integer", "minimum": 1, "description": "The release to run."}},
         required=("workspace_id", "version"), idempotent=True),
    Tool("call_workspace_service", "Call Workspace service endpoint",
         "Call one declared endpoint as you, waking the service if it is asleep. Use it to check a release. "
         "A write or external endpoint does what it says for real. Not available to an external collaborator "
         "on a customer's Workspace.",
         call_workspace_service,
         properties={"workspace_id": _WORKSPACE_ID, "endpoint": string("The endpoint's declared name."),
                     "path_values": obj("A value for each {placeholder} in the endpoint's path."),
                     "query": obj("Query-string values."),
                     "body": {"description": "JSON body for POST, PUT or PATCH."}},
         required=("workspace_id", "endpoint"), destructive=True),
    Tool("read_workspace_service_log", "Read Workspace service log",
         "The newest log lines of the running service: requests (endpoint, status, ms), printed output, "
         "unhandled errors and refusals to start. Empty while the service is asleep.",
         read_workspace_service_log,
         properties={"workspace_id": _WORKSPACE_ID,
                     "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "description": "Lines (default 200)."}},
         required=("workspace_id",), read_only=True, idempotent=True),
    Tool("build_workspace_server", "Build Workspace server",
         "Build the Workspace's independent code server into an image: from a GitHub repository (source {kind: "
         "github, repo: owner/name, ref?: branch, tag or commit, path?: a folder to build on its own}; a public "
         "repository needs no GitHub connection, a private one is read with yours) or from one of "
         "the Workspace's code projects (source {kind: project, project_id}). It uses the repository's Dockerfile, or "
         "builds a plain Node app (npm start) or Python app (Procfile web line) without one. The build runs on a "
         "build machine with no network except image registries and package hosts. Answers at once with the build "
         "queued; poll get_workspace_server_build until it has succeeded or failed. Pro plan and above. "
         "With release (the settings release_workspace_server takes) it is a one-command deploy: once the build "
         "succeeds it is released with them, rehearsed on a copy of the data first; release_plan.outcome on the "
         "build then says the version released, or why not. A build from a Blueprint (source kind blueprint) is "
         "already built: release it with release_workspace_server once its release_plan.env names are set.",
         build_workspace_server,
         properties={"workspace_id": _WORKSPACE_ID,
                     "source": {"type": "object", "description": "Where the code is.", "properties": {
                         "kind": {"type": "string", "enum": ["github", "project"]},
                         "repo": {"type": "string", "description": "owner/name (github)."},
                         "ref": {"type": "string", "description": "Branch, tag or commit (github; default branch if left out)."},
                         "path": {"type": "string", "description": "A folder of the repository to build as the source (github)."},
                         "project_id": {"type": "string", "description": "The code project (project)."}},
                         "required": ["kind"]},
                     "dockerfile": {"type": "string", "description": "Path of the Dockerfile in the source (default Dockerfile)."},
                     "release": {"type": "object", "description": "Release it once built, with these settings: port, "
                                 "health_path, migrate_command, outbound, scenarios, memory, cpus, models, env_from."}},
         required=("workspace_id", "source"), open_world=True),
    Tool("get_workspace_repository", "Get Workspace repository",
         "The GitHub repository this Workspace deploys from (repository, branch, folder, whether new commits deploy "
         "on push, the newest commit seen), its recent deploys newest "
         "first, and in_use: the deploy whose result is in place. repository.hook is GitHub's push webhook for the "
         "link: managed true when Manor added it on GitHub, else problem says why not (github_not_connected, "
         "not_admin, repository_archived, address_not_public, github_unreachable) and a person adds it with url "
         "and secret where one can (the secret "
         "is shown to the Workspace's managers); last_signal_at is when GitHub last sent a signed signal; "
         "github_connected is whether you have a GitHub connection Manor can link with. "
         "A deploy has trigger (link, push, manual, "
         "rollback), status (queued, running, deployed, failed), commit (message, author), found (what the commit "
         "holds), steps (read, build, server, publish, update, switch; each pending, running, done, skipped or "
         "failed with detail), error, and the server_version and blueprint_version it made.",
         get_workspace_repository, properties={"workspace_id": _WORKSPACE_ID},
         required=("workspace_id",), read_only=True, idempotent=True),
    Tool("inspect_workspace_repository", "Inspect Workspace repository",
         "What linking a GitHub address would deploy, read from its newest commit; nothing is saved. Returns repo, "
         "branch (\"\" = the default branch), default_branch, path, sha, commit, and found: blueprint ({kind: source "
         "(a folder with manor.json, from export_blueprint format source) | json (blueprint.json) | package (.manor), "
         "path} or null), server ({how: dockerfile | node | python, settings_path?: manor-server.json} or null) and "
         "code_without_server, and private: true when it is a private repository read with your GitHub connection. A "
         "private repository without a GitHub connection that can read it answers github_not_connected.",
         inspect_workspace_repository,
         properties={"workspace_id": _WORKSPACE_ID,
                     "url": string("A GitHub address: the repository, or one of its branches or folders "
                                   "(https://github.com/owner/name/tree/main/manor), or owner/name."),
                     "branch": string("A branch, instead of the address's (\"\" = the default branch)."),
                     "path": string("The folder the Workspace lives in, instead of the address's (\"\" = all of it).")},
         required=("workspace_id", "url"), read_only=True, idempotent=True, open_world=True),
    Tool("link_workspace_repository", "Link Workspace repository",
         "Deploy this Workspace from a GitHub repository: link it and deploy its newest commit now. A public one "
         "needs no GitHub connection; a private one is read with your GitHub connection now and the linking person's "
         "for every deploy after (a deploy whose connection is missing or cannot read it stops with "
         "github_not_connected, changing nothing). After "
         "that, each push to the branch is deployed as soon as GitHub signals it, as the person who linked it: "
         "Manor adds the push webhook on GitHub itself with your GitHub connection (repository.hook.managed true). "
         "When it cannot (repository.hook.problem: github_not_connected, not_admin on the repository, "
         "address_not_public for a Manor GitHub cannot reach; repository_archived: the repository is read-only "
         "on GitHub, so it takes no webhook and no pushes: link a live repository instead), connect a GitHub "
         "account that administers the "
         "repository and call set_workspace_repository_auto with auto true, or have the owner add repository.hook's "
         "url and secret under GitHub Settings > Webhooks (content type application/json, push events). Nothing "
         "polls GitHub; without "
         "the webhook it deploys only through deploy_workspace_repository. Pushes during a deploy are kept and the "
         "newest is deployed when it ends. A deploy "
         "builds the commit's server and releases it if it has one (Dockerfile, or a Node or Python app; release "
         "settings from manor-server.json), then publishes its Blueprint as the Workspace's next release and "
         "updates the Workspace to it (the author's changes taken, the Workspace's own edits kept), each rehearsed "
         "on a copy of the data first; any failed step leaves the Workspace as it was. Linking again replaces the "
         "link. Follow it with get_workspace_repository.",
         link_workspace_repository,
         properties={"workspace_id": _WORKSPACE_ID,
                     "url": string("A GitHub address: the repository, or one of its branches or folders, or owner/name."),
                     "branch": string("A branch, instead of the address's (\"\" = the default branch)."),
                     "path": string("The folder the Workspace lives in, instead of the address's (\"\" = all of it).")},
         required=("workspace_id", "url"), destructive=True, open_world=True),
    Tool("set_workspace_repository_auto", "Turn Workspace repository auto-deploy on or off",
         "Whether pushes GitHub signals for the linked branch deploy on their own (auto true) or only when "
         "deploy_workspace_repository is called. Turning it on also adds the push webhook on GitHub when it is "
         "still missing (see repository.hook in the answer).",
         set_workspace_repository_auto,
         properties={"workspace_id": _WORKSPACE_ID, "auto": {"type": "boolean"}},
         required=("workspace_id", "auto"), idempotent=True),
    Tool("unlink_workspace_repository", "Unlink Workspace repository",
         "Stop deploying this Workspace from its repository and remove the webhook Manor added on GitHub. What it "
         "deployed stays in place, and so does the list of deploys. hook_left names the repository when the "
         "webhook could not be removed (its signals are refused from now on; its owner deletes it in GitHub).",
         unlink_workspace_repository, properties={"workspace_id": _WORKSPACE_ID},
         required=("workspace_id",), destructive=True),
    Tool("deploy_workspace_repository", "Deploy Workspace repository",
         "Deploy the linked branch's newest commit now, or one earlier commit again (sha, its full id), the same way "
         "a new commit is deployed. One deploy at a time per Workspace (deploy_running otherwise).",
         deploy_workspace_repository,
         properties={"workspace_id": _WORKSPACE_ID, "sha": string("A commit's full 40-character id (default: newest).")},
         required=("workspace_id",), destructive=True, open_world=True),
    Tool("rollback_workspace_repository", "Roll back Workspace repository deploy",
         "Go back to what an earlier deployed deploy put in place: switch the server to its version and update the "
         "Workspace to its Blueprint release, without building. It stays until the next commit is deployed.",
         rollback_workspace_repository,
         properties={"workspace_id": _WORKSPACE_ID, "deploy_id": string("A deploy whose status is deployed.")},
         required=("workspace_id", "deploy_id"), destructive=True),
    Tool("list_workspace_server_builds", "List Workspace server builds",
         "The Workspace's recent server builds, newest first: source (with the commit built), status, image, "
         "why it failed and what the build was refused.",
         list_workspace_server_builds,
         properties={"workspace_id": _WORKSPACE_ID,
                     "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Builds (default 20)."}},
         required=("workspace_id",), read_only=True, idempotent=True),
    Tool("get_workspace_server_build", "Get Workspace server build",
         "One server build with the end of its log. Status: queued, fetching, building, pushing, succeeded, failed.",
         get_workspace_server_build,
         properties={"workspace_id": _WORKSPACE_ID, "build_id": string("The build.")},
         required=("workspace_id", "build_id"), read_only=True, idempotent=True),
    Tool("get_workspace_server", "Get Workspace server",
         "The Workspace's independent server: the version in use, whether it is awake, its releases (build, image, "
         "port, health path, migration, outbound domains, scenarios) and the names of its environment variables.",
         get_workspace_server, properties={"workspace_id": _WORKSPACE_ID},
         required=("workspace_id",), read_only=True, idempotent=True),
    Tool("release_workspace_server", "Release Workspace server",
         "Release a succeeded build as the Workspace's server. It is rehearsed first on a copy of the Workspace's "
         "data: the migration command runs once on the copy, the server starts there and must answer on its port "
         "at health_path, then each scenario must get its expected status and JSON fields. Only then does it take "
         "over (started beside the version in use, which stops once the new one is healthy; the migration runs on "
         "the live database first). A failed rehearsal answers rehearsal_failed with the steps and changes "
         "nothing. Its running time (rehearsals and migrations included) is billed to the Workspace by memory; "
         "a Workspace out of credits answers credits_exhausted and its running server sleeps until it can pay. "
         "The server has no network except its database, the outbound domains listed here and, unless "
         "models is false, its model channel: OPENAI_BASE_URL / ANTHROPIC_BASE_URL (and placeholder keys) point the "
         "OpenAI and Anthropic SDKs at Manor's models (Chat Completions, Responses, Messages; streaming), with the "
         "company's key and allowed models, billed to the Workspace within its budget. Setting OPENAI_API_KEY or "
         "ANTHROPIC_API_KEY in the environment instead calls that provider directly (declare its domain).",
         release_workspace_server,
         properties={"workspace_id": _WORKSPACE_ID, "build_id": string("A succeeded build (build_workspace_server)."),
                     "port": {"type": "integer", "description": "The port it listens on, given as PORT (default 8080)."},
                     "health_path": string("A path that answers once it is up (default /)."),
                     "migrate_command": string("A shell command run once before it takes over, e.g. npx prisma migrate deploy."),
                     "outbound": {"type": "array", "maxItems": 20, "items": {"type": "string"},
                                  "description": "The only internet domains it may reach (api.stripe.com, *.feishu.cn)."},
                     "scenarios": {"type": "array", "maxItems": 30, "description": "Requests a rehearsal makes in order.",
                                   "items": {"type": "object", "properties": {
                                       "name": {"type": "string"}, "method": {"type": "string"}, "path": {"type": "string"},
                                       "body": {}, "expect_status": {"type": "integer"},
                                       "expect_body": {"type": "object", "description": "Fields the JSON answer must hold."}},
                                       "required": ["name", "path", "expect_status"]}},
                     "memory": string("Memory, e.g. 512m or 1g (default 512m)."),
                     "cpus": {"type": "number", "description": "CPUs, up to 4 (default 0.5)."},
                     "models": {"type": "boolean", "description": "Its model channel to Manor's models (default true)."},
                     "env_from": {"type": "object", "maxProperties": 20, "description":
                                  "Variables read from the Workspace company's connected account at each start, "
                                  "never typed or stored: {\"STRIPE_KEY\": {\"integration\": \"stripe\", \"field\": "
                                  "\"api_key\"}}. In a Blueprint the account becomes a connection the installer makes, "
                                  "and the installed server goes live once it is connected.",
                                  "additionalProperties": {"type": "object", "properties": {
                                      "integration": {"type": "string"}, "field": {"type": "string"}},
                                      "required": ["integration", "field"]}},
                     "note": string("What changed.")},
         required=("workspace_id", "build_id"), open_world=True),
    Tool("switch_workspace_server", "Switch Workspace server",
         "Go back or forward to a released server version. It starts beside the one in use and takes over once "
         "healthy; migrations are not run again.",
         switch_workspace_server,
         properties={"workspace_id": _WORKSPACE_ID, "version": {"type": "integer", "description": "The version."}},
         required=("workspace_id", "version"), open_world=True),
    Tool("set_workspace_server_env", "Set Workspace server environment",
         "Set environment variables of the Workspace's server (a value) or remove them (null): API keys and other "
         "settings. Values are kept encrypted and never shown again; only names are listed. UPPER_CASE names; "
         "PORT, DATABASE_URL and the proxy variables are Manor's. Used from the next start or release. A server "
         "installed from a Blueprint takes only the names its author declared (locked_by_author otherwise).",
         set_workspace_server_env,
         properties={"workspace_id": _WORKSPACE_ID,
                     "values": {"type": "object", "additionalProperties": {"type": ["string", "null"]},
                                "description": "NAME -> value, or null to remove."}},
         required=("workspace_id", "values"), destructive=True),
    Tool("set_workspace_server_entry", "Set Workspace server address",
         "Open or change the server's public address ({slug} under the sites domain): `access` members (the "
         "default: visitors sign in with Manor, only people who can see this Workspace get in, and the server "
         "receives X-Manor-User-Id / X-Manor-User-Email) or public; `online` false takes it offline; "
         "`custom_domain` binds a domain (pending until a CNAME points at the sites domain) or \"\" removes it. "
         "Every request reaches the server, waking it when it sleeps; visitors are rate-limited per address.",
         set_workspace_server_entry,
         properties={"workspace_id": _WORKSPACE_ID, "access": {"type": "string", "enum": ["members", "public"]},
                     "online": {"type": "boolean"}, "custom_domain": string("A domain such as app.example.com, or \"\" to remove.")},
         required=("workspace_id",), destructive=True, open_world=True),
    Tool("check_workspace_server_domain", "Check Workspace server domain",
         "Check whether the server's custom domain points here yet; once it does it serves the server.",
         check_workspace_server_domain,
         properties={"workspace_id": _WORKSPACE_ID},
         required=("workspace_id",), idempotent=True, open_world=True),
    Tool("try_workspace_server", "Try Workspace server",
         "Send one request to the Workspace's server as a test, waking it if it sleeps: its status and answer "
         "(the first 64 KB). It acts on the Workspace's live data as you.",
         try_workspace_server,
         properties={"workspace_id": _WORKSPACE_ID, "method": {"type": "string", "enum": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
                     "path": string("A path starting with /."), "body": {"description": "A JSON body."}},
         required=("workspace_id",), open_world=True),
    Tool("read_workspace_server_log", "Read Workspace server log",
         "The end of the running server's own output. Empty while it sleeps.",
         read_workspace_server_log,
         properties={"workspace_id": _WORKSPACE_ID,
                     "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "description": "Lines (default 200)."}},
         required=("workspace_id",), read_only=True, idempotent=True),
    Tool("list_workspace_rehearsals", "List Workspace rehearsals",
         "Rehearsals of structure changes and service releases on copies of the Workspace's data, newest "
         "first: cause, passed, whether rows were copied, and every step with what failed.",
         list_workspace_rehearsals,
         properties={"workspace_id": _WORKSPACE_ID,
                     "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "How many (default 20)."}},
         required=("workspace_id",), read_only=True, idempotent=True),
    Tool("rehearse_workspace_change", "Rehearse a Workspace change",
         "Try structure changes and/or a service release on a copy of the Workspace's data without "
         "changing the Workspace: the same rehearsal a release, a structure change or a Blueprint update "
         "goes through first (new structure, service started, its scenarios, recent real reads replayed). "
         "Without `service`, the release in use runs on the changed copy. Returns passed, a summary and every "
         "step. Use it to check a change before deploying it, e.g. from CI on a pull request.",
         rehearse_workspace_change,
         properties={"workspace_id": _WORKSPACE_ID, "migrations": _MIGRATIONS, "service": _SERVICE},
         required=("workspace_id",), idempotent=True),
    Tool("upsert_stat", "Create or update Workspace Stat",
         "Create (no stat_id) or update a Workspace Stat. Create from library_key, or a custom Stat "
         "with key and name. collector_type manual | workspace_internal | integration | public_post | "
         "agent_review. An agent_review Stat takes collector_config {workflow_slug, assessment: "
         "{subject: \"workspace\", rubric, scale: {minimum, maximum?}, missing_evidence: \"unknown\"}} "
         "and no collection_cadence: its assessment Workflow's single schedule sets the cadence. "
         "Changing the collector starts a new revision, so earlier assessments no longer count as current. "
         "value_limit {at_least: n} or {at_most: n} is the value the Stat must stay within (a Flow's cost "
         "ceiling, a completion floor); readers return value_limit_state kept | broken | unknown, and a "
         "Blueprint carries it. On update only the fields you pass change (value_limit null removes it); "
         "status pauses or resumes the Stat.",
         upsert_stat,
         properties={"workspace_id": _WORKSPACE_ID,
                     "stat_id": string("Update this Stat; omit to create."),
                     "library_key": string("Create from this Stats library entry (create only)."),
                     "key": string("Stable Stat key, e.g. weekly_new_guests (create only)."),
                     "name": string("Display name."),
                     "description": string("What the number means."),
                     "value_type": {"enum": ["number", "percent", "currency", "duration"], "default": "number",
                                    "description": "Create only."},
                     "unit": string("Unit label, e.g. guests."),
                     "window": string("latest (default), lifetime, rolling_24h, rolling_7d, rolling_30d, "
                                     "calendar_week, calendar_month …"),
                     "collector_type": {"enum": ["manual", "workspace_internal", "integration",
                                                 "public_post", "agent_review"]},
                     "collector_config": obj("Collector configuration; see the description for agent_review."),
                     "collection_cadence": string("Collection cadence for collectors that poll; never for agent_review."),
                     "freshness_limit_seconds": {"type": "integer", "minimum": 60},
                     "goal_eligible": boolean("Goals may measure this Stat."),
                     "value_limit": {"type": ["object", "null"],
                                     "description": "{\"at_least\": n} or {\"at_most\": n}; null removes it."},
                     "status": {"enum": ["active", "paused"], "description": "Update only."}},
         required=("workspace_id",), destructive=True),
    Tool("add_assessed_metrics", "Add assessed metrics",
         "Track audience metrics from list_stats' assessment_templates (e.g. latest_video_views, "
         "followers) that an agent assesses from Workspace evidence on a schedule. Creates the Stats, "
         "the Workspace's one assessment Workflow and its enabled schedule (repeat calls add metrics "
         "to the same Workflow). Scheduled runs spend credits. For custom rubrics build the "
         "assessment Workflow yourself and use upsert_stat.",
         add_assessed_metrics,
         properties={"workspace_id": _WORKSPACE_ID,
                     "templates": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 10},
                     "service_key": string("Service whose agent assesses; defaults to the Workspace's only one."),
                     "cadence": {"enum": ["daily", "weekly"], "default": "daily"}},
         required=("workspace_id", "templates"), destructive=True),
    Tool("create_upload", "Create file upload",
         "Get a 30-minute upload URL for a local file (a Blueprint payload or a Knowledge "
         "document). Run the returned curl command from the file's directory, then pass "
         "upload_id to validate_blueprint, install_blueprint, compare_blueprints or "
         "add_knowledge_document.",
         create_upload,
         properties={"filename": string("Local file name, e.g. blueprint.json."),
                     "content_type": string("MIME type, e.g. application/json or application/pdf.")},
         required=("filename",)),
    Tool("add_knowledge_document", "Add Knowledge document",
         "Add a document to a Workspace's Knowledge (its Knowledge folder unless folder_id is "
         "given). Pass text as 'content' with a filename, or a file uploaded via create_upload.",
         add_knowledge_document,
         properties={"workspace_id": _WORKSPACE_ID,
                     "filename": string("Document file name, e.g. pricing.md."),
                     "content": string("Text/Markdown content."),
                     "upload_id": string("A completed create_upload upload."),
                     "folder_id": string("Target folder instead of the Workspace Knowledge folder.")},
         required=("workspace_id",)),
]


def _operation_tool(entry) -> Tool:
    async def stage_operation(ctx: ToolContext, args: dict) -> Any:
        if set(args) - {"workspace_id", "draft_id", "payload"}:
            raise ToolError("pass workspace_id, payload, and optionally draft_id; this tool's operation is fixed")
        return await stage_change(ctx, {
            "workspace_id": require(args, "workspace_id"), "draft_id": args.get("draft_id"),
            "patches": [{"op": entry.canonical, "payload": require(args, "payload")}],
        })

    return Tool(
        operation_tool_name(entry.canonical), f"Stage {entry.canonical.replace('.', ' ')}",
        f"Stage this specific Workspace change: {entry.summary}. "
        "Creates or appends to an open operation draft and returns validation, diff and review_fingerprint. "
        "No live configuration changes until the user reviews it and apply_workspace_change commits that exact draft.",
        stage_operation,
        properties={"workspace_id": _WORKSPACE_ID, "payload": entry.payload_schema,
                    "draft_id": string("Append this change to an existing open draft; omit for a new draft.")},
        required=("workspace_id", "payload"),
    )


TOOLS.extend(_operation_tool(entry) for entry in PUBLISHED_OPERATIONS)

__all__ = ["TOOLS", "ManorApiError"]
