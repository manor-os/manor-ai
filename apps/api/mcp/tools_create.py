"""Create a Workspace: blank, or from a description through Manor's Workspace Architect."""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

from apps.api.mcp.manor_api import ManorApiError
from apps.api.mcp.registry import Tool, ToolContext, ToolError, obj, require, route, string
from packages.core.models.base import generate_ulid

logger = logging.getLogger(__name__)

_WS = route("/api/v1/workspaces")
_DRAFTS = route("/api/v1/workspace-drafts")

_CREATE_FIELDS = ("description", "category", "kind", "primary_work", "operating_context")
_WORKSPACE_KEYS = ("id", "name", "description", "kind", "category", "status", "can_manage", "created_at")
_DRAFT_KEYS = ("status", "ready", "working", "plan", "build_progress", "missing", "suggested_blueprint",
               "applied_blueprint_id", "finalized_workspace_id", "updated_at")
_DEFAULT_WAIT_SECONDS = 30
_MAX_WAIT_SECONDS = 90

# An Architect turn takes minutes. It runs as the REST route in a task of its
# own that outlives the tool call; these references keep it alive after the
# call returns "working".
_TURNS: set[asyncio.Task] = set()


async def create_workspace(ctx: ToolContext, args: dict) -> Any:
    body = {"name": require(args, "name"), **{key: args[key] for key in _CREATE_FIELDS if args.get(key)}}
    workspace = await ctx.api.post(_WS, body)
    return {**{key: workspace.get(key) for key in _WORKSPACE_KEYS},
            "note": "The Workspace is empty. Configure it with the stage_workspace_* tools, "
                    "upsert_workflow and upsert_skill, then apply_workspace_change."}


def _latest_reply(draft: dict) -> dict:
    """The Architect's answer to the latest message; none while that is the user's."""
    messages = draft.get("messages") or []
    return messages[-1] if messages and messages[-1].get("role") == "assistant" else {}


def _question(draft: dict) -> Any:
    """The Architect's open question rides on its latest reply as answer choices."""
    return _latest_reply(draft).get("question")


def _reply(draft: dict) -> Any:
    return _latest_reply(draft).get("content")


def _next_step(draft_id: str, draft: dict) -> str:
    if draft.get("working"):
        designing = [part for part, state in (draft.get("build_progress") or {}).items()
                     if state not in {"accepted", "skipped"}]
        return (f"The Architect is still working{' (designing ' + ', '.join(designing) + ')' if designing else ''}. "
                f"Call get_workspace_draft with draft_id={draft_id} until working is false to read its reply.")
    if draft.get("status") == "finalized":
        return f"Created Workspace {draft.get('finalized_workspace_id')}; read it with get_workspace."
    messages = draft.get("messages") or []
    if messages and messages[-1].get("role") == "user":
        return ("The Architect stopped before answering the latest message. To go on, send a message "
                f"with continue_workspace_draft (draft_id={draft_id}); it sees the conversation so far.")
    if (draft.get("plan") or {}).get("trying"):
        return ("The plan is built and Manor is trying its Workflows with sample values before it creates the "
                f"Workspace. Call get_workspace_draft with draft_id={draft_id} until finalized_workspace_id is set.")
    if draft.get("ready"):
        return (f"The draft is ready. Review it with get_workspace_draft, then call "
                f"finalize_workspace_draft with draft_id={draft_id} to create the Workspace.")
    plan = draft.get("plan") or {}
    if plan.get("phase") == "plan" and plan.get("ready"):
        return ("The plan is complete and nothing is built yet. Review it with get_workspace_draft "
                "(fields._build_spec), change it with continue_workspace_draft, or confirm it with "
                f"finalize_workspace_draft (draft_id={draft_id}): Manor then builds it and creates the Workspace.")
    if plan.get("phase") == "building":
        if plan.get("delayed"):
            return ("The build is taking longer than expected and the team running Manor has been told; the plan "
                    "is saved and there is nothing to do now. Check back with get_workspace_draft later, or "
                    "change the plan with continue_workspace_draft.")
        if _question(draft):
            return ("The Architect needs an answer before it can go on building: answer with "
                    "continue_workspace_draft (question.options are suggested answers).")
        return ("Manor goes on building the confirmed plan by itself. Call get_workspace_draft with "
                f"draft_id={draft_id} until finalized_workspace_id is set.")
    return ("Answer the Architect (question.options are suggested answers) or ask for changes "
            "with continue_workspace_draft.")


def _turn(result: dict) -> dict:
    draft = result.get("draft") or {}
    return {"draft_id": draft.get("id"), "reply": result.get("reply"), "question": _question(draft),
            **{key: draft.get(key) for key in _DRAFT_KEYS}, "next_step": _next_step(draft.get("id"), draft)}


def _document_ids(args: dict) -> dict:
    return {"document_ids": args["document_ids"]} if args.get("document_ids") else {}


def _turn_done(task: asyncio.Task) -> None:
    _TURNS.discard(task)
    error = None if task.cancelled() else task.exception()
    # A busy draft or a refused message is the caller's to read; log what is not.
    if error is not None and not (isinstance(error, ManorApiError) and error.status_code < 500):
        logger.warning("Workspace draft turn from MCP failed: %r", error)


async def _run_turn(draft_id: str, call: Callable[[], Awaitable[Any]], args: dict) -> dict:
    """Run the turn's REST call in its own task; wait up to wait_seconds for it."""
    wait = min(max(float(args.get("wait_seconds", _DEFAULT_WAIT_SECONDS) or 0), 0), _MAX_WAIT_SECONDS)
    task = asyncio.get_running_loop().create_task(call())
    _TURNS.add(task)
    task.add_done_callback(_turn_done)
    done, _ = await asyncio.wait({task}, timeout=wait)
    if not done:
        return {"draft_id": draft_id, "status": "working", "working": True,
                "next_step": _next_step(draft_id, {"working": True})}
    try:
        return _turn(task.result())
    except ManorApiError as exc:
        if exc.status_code == 409 and isinstance(exc.detail, dict) and exc.detail.get("code") == "draft_busy":
            raise ToolError(
                f"The Architect is still working on draft {draft_id}, so this message was not sent. "
                f"Call get_workspace_draft with draft_id={draft_id} until working is false, then send "
                "it again."
            ) from exc
        raise


async def start_workspace_draft(ctx: ToolContext, args: dict) -> Any:
    # Choosing the id up front lets a turn that outlasts the wait be read back.
    draft_id = generate_ulid()
    body = {"initial_brief": require(args, "brief"), "draft_id": draft_id, **_document_ids(args)}
    return await _run_turn(draft_id, lambda: ctx.api.post(_DRAFTS, body), args)


async def continue_workspace_draft(ctx: ToolContext, args: dict) -> Any:
    draft_id = require(args, "draft_id")
    body = {"message": require(args, "message"), **_document_ids(args)}
    path = route(_DRAFTS + "/{draft_id}/messages", args)  # refused here, not in the turn's own task
    return await _run_turn(draft_id, lambda: ctx.api.post(path, body), args)


async def get_workspace_draft(ctx: ToolContext, args: dict) -> Any:
    draft_id = args.get("draft_id")
    if draft_id:
        draft = await ctx.api.get(route(_DRAFTS + "/{draft_id}", args)) or {}
        return {**draft, "draft_id": draft_id, "reply": _reply(draft), "question": _question(draft),
                "next_step": _next_step(draft_id, draft)}
    drafts = await ctx.api.get(_DRAFTS, status=args.get("status"))
    return [{"draft_id": draft.get("id"), "name": (draft.get("fields") or {}).get("name"),
             **{key: draft.get(key) for key in _DRAFT_KEYS}} for draft in drafts or []]


async def preview_workspace_draft_page(ctx: ToolContext, args: dict) -> Any:
    """The page a planned draft gives its person, read with sample records; trimmed to what a reviewer reads."""
    draft_id = require(args, "draft_id")
    read = await ctx.api.get(route(_DRAFTS + "/{draft_id}/page-preview", args)) or {}
    view = read.get("view") or {}
    return {
        "draft_id": draft_id,
        "title": view.get("title"), "description": view.get("description"), "layout": (view.get("config") or {}).get("layout"),
        "theme": (view.get("config") or {}).get("theme"),
        "actions": [{"title": row.get("title"), "kind": row.get("kind")} for row in view.get("actions") or []],
        "sections": read.get("sections") or {},
        "views": {key: {"contexts": (listed.get("items") or [])[:5]} for key, listed in (read.get("contexts") or {}).items()},
        "data": read.get("data") or {},
        "sampled": read.get("sampled") or [],
        "note": ("Sample records stand in for the person's. This is the page Create approves with the plan; to "
                 "change it, ask the Architect with continue_workspace_draft."),
    }


async def list_workspace_recommendations(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.get(route(_DRAFTS + "/recommendations"))


async def update_workspace_draft_fields(ctx: ToolContext, args: dict) -> Any:
    fields = require(args, "fields")
    if not isinstance(fields, dict):
        raise ToolError("'fields' must be an object of draft fields")
    draft = await ctx.api.patch(route(_DRAFTS + "/{draft_id}/fields", args), fields)
    return {"draft_id": draft.get("id"), "fields": draft.get("fields"),
            **{key: draft.get(key) for key in _DRAFT_KEYS}}


async def apply_blueprint_to_workspace_draft(ctx: ToolContext, args: dict) -> Any:
    draft = await ctx.api.post(route(_DRAFTS + "/{draft_id}/apply-blueprint", args),
                               {"blueprint_id": require(args, "blueprint_id")})
    return {"draft_id": draft.get("id"), "name": (draft.get("fields") or {}).get("name"),
            **{key: draft.get(key) for key in _DRAFT_KEYS}}


async def finalize_workspace_draft(ctx: ToolContext, args: dict) -> Any:
    draft_id = require(args, "draft_id")
    draft = await ctx.api.get(route(_DRAFTS + "/{draft_id}", args)) or {}
    phase = (draft.get("plan") or {}).get("phase")
    if phase == "building":
        # Already confirmed: Manor builds it on by itself, so there is nothing to confirm again.
        return {"draft_id": draft_id, **{key: draft.get(key) for key in _DRAFT_KEYS},
                "note": _next_step(draft_id, draft)}
    if phase == "plan":
        # A plan is confirmed, then built in the background; the Workspace follows with no further call.
        try:
            draft = await ctx.api.post(route(_DRAFTS + "/{draft_id}/build", args)) or {}
        except ManorApiError as exc:
            if exc.status_code == 409 and isinstance(exc.detail, dict) and exc.detail.get("code") == "plan_not_ready":
                raise ToolError(f"{exc.detail.get('message')}. Go on with continue_workspace_draft.") from exc
            raise
        if draft.get("status") != "finalized":
            return {"draft_id": draft_id, **{key: draft.get(key) for key in _DRAFT_KEYS},
                    "note": ("Plan confirmed; Manor is building it and creates the Workspace when it is done. Call "
                             f"get_workspace_draft with draft_id={draft_id} until finalized_workspace_id is set "
                             "(working and build_progress show it going).")}
        return {"workspace_id": draft.get("finalized_workspace_id"),
                "note": "Read it with get_workspace; refine it with the stage_workspace_* tools."}
    result = await ctx.api.post(route(_DRAFTS + "/{draft_id}/finalize", args))
    return {"workspace_id": result.get("workspace_id"),
            "note": "Read it with get_workspace; refine it with the stage_workspace_* tools."}


_DRAFT_ID = string("Workspace draft id (from start_workspace_draft or get_workspace_draft).")
_DOCUMENT_IDS = {"type": "array", "items": {"type": "string"}, "maxItems": 20,
                 "description": "Knowledge document ids the Architect should read (e.g. the customer's brief)."}
_WAIT_SECONDS = {"type": "number", "minimum": 0, "maximum": _MAX_WAIT_SECONDS, "default": _DEFAULT_WAIT_SECONDS,
                 "description": "How long to wait for the Architect's reply (0 = return at once)."}

TOOLS = [
    Tool("create_workspace", "Create Workspace",
         "Create an empty Workspace with a name and description; you then configure everything "
         "yourself. To have Manor's Workspace Architect design it from a description instead, use "
         "start_workspace_draft. Counts against the team's Workspace limit.",
         create_workspace,
         properties={"name": string("Workspace name."),
                     "description": string("What the Workspace is for."),
                     "category": string("Category, e.g. marketing, support."),
                     "kind": string("Kind of operating unit, e.g. business, team, project."),
                     "primary_work": string("The main work it does."),
                     "operating_context": string("Who it serves and where.")},
         required=("name",)),
    Tool("start_workspace_draft", "Start Workspace draft",
         "Describe the Workspace you want; Manor's Workspace Architect drafts its services, agents, "
         "workflows, goals and rules and replies, often with a question (question.options are the "
         "suggested answers). Answer with continue_workspace_draft until ready is true, or until "
         "plan.ready is true for a draft that is planned first (plan is set: the Architect writes the "
         "plan, fields._build_spec, and builds nothing before you confirm it); then "
         "finalize_workspace_draft creates it. A turn often takes a few minutes: this waits up to "
         "wait_seconds, then returns status working with the draft_id while the turn goes on; read "
         "the reply with get_workspace_draft once working is false (build_progress shows each part "
         "meanwhile). next_step says what to do next. Nothing is created until finalize.",
         start_workspace_draft,
         properties={"brief": string("What the Workspace should do, for whom, in the customer's words."),
                     "document_ids": _DOCUMENT_IDS, "wait_seconds": _WAIT_SECONDS},
         required=("brief",)),
    Tool("continue_workspace_draft", "Continue Workspace draft",
         "Send the next message to the Workspace Architect (an answer to its question or a change) and "
         "read its reply, readiness (ready, missing, plan) and any new question. Waits up to wait_seconds; "
         "status working means the turn goes on: poll get_workspace_draft until working is false "
         "(build_progress shows each part being designed: pending, candidate, accepted, skipped). "
         "While a turn is running the draft is busy and a new message is refused, not queued.",
         continue_workspace_draft,
         properties={"draft_id": _DRAFT_ID, "message": string("Your reply to the Architect."),
                     "document_ids": _DOCUMENT_IDS, "wait_seconds": _WAIT_SECONDS},
         required=("draft_id", "message")),
    Tool("list_workspace_recommendations", "List recommended Workspaces",
         "Workspaces worth creating for the signed-in user, from their memories, Workspaces, "
         "connected integrations, public information about their company and the goal they picked. "
         "Marketplace Blueprints come first, then at most one Workspace to build from scratch. "
         "Each item has a blueprint_id (null for one to build), title, reason, a brief to pass to "
         "start_workspace_draft, and may have an outline (work, crew, know, ask: how it would run). "
         "business is a guess at what the user's business is (category, label, detail, and an "
         "unfinished first-person prompt), or null without evidence. goal is the goal the user "
         "picked for their business (empty when unset) and goal_options are goals to offer them. "
         "status pending means suggestions are still being prepared, for a first result or for a "
         "newly picked goal.",
         list_workspace_recommendations,
         read_only=True, idempotent=True),
    Tool("get_workspace_draft", "Get Workspace draft",
         "One draft with its full proposed configuration (fields), conversation, the Architect's "
         "reply to the latest message and its question (none when it stopped before answering; "
         "next_step says how to go on), readiness, working (a turn is still running), plan (set for a "
         "draft planned first: phase plan, building, built or created; trying while a built plan's Workflows are "
         "tried with sample values before the Workspace is created; ready when the plan can be "
         "confirmed; missing what it still needs (page while its App page is being designed); page, the "
         "App page shown beside the plan: version, changes from the last one, from_build when the build had to "
         "change the page that was approved; delayed when a build ran out of attempts), build_progress (each part of a larger build: "
         "pending, candidate, accepted, skipped, lead), activity (while a turn runs: its steps so far, one row per "
         "Architect tool call and one per part designer with what it is doing now) and next_step; or, without "
         "draft_id, your drafts.",
         get_workspace_draft,
         properties={"draft_id": _DRAFT_ID,
                     "status": {"enum": ["active", "ready", "finalized", "abandoned"],
                                "description": "Without draft_id: only drafts in this status."}},
         read_only=True, idempotent=True),
    Tool("preview_workspace_draft_page", "Preview a draft's App page",
         "The App page a planned draft gives its person, read the way the App page reads itself with sample "
         "records standing in for theirs (nothing is created or kept): its title, actions, sections and the "
         "first rows each view shows. The page is designed with the plan's Workflows before the plan is "
         "confirmed, and confirming the plan approves this page. Read it once plan.page is set.",
         preview_workspace_draft_page,
         properties={"draft_id": _DRAFT_ID}, required=("draft_id",),
         read_only=True, idempotent=True),
    Tool("update_workspace_draft_fields", "Update Workspace draft fields",
         "Set top-level fields of a draft directly (e.g. name, heartbeat_enabled, "
         "knowledge_attachments approvals) as the setup screen does; only the keys you pass change. "
         "`strategist` is the planning policy the Workspace's own reviews plan from: business_model "
         "(model_type, primary_signal, anti_signals), priors (situations to react to and the limits a "
         "response keeps), do_not_propose, proposal_shape, voice; it replaces the draft's previous "
         "policy. Returns the updated fields and readiness.",
         update_workspace_draft_fields,
         properties={"draft_id": _DRAFT_ID,
                     "fields": obj("Field values by name, as returned in get_workspace_draft fields.")},
         required=("draft_id", "fields"), idempotent=True),
    Tool("apply_blueprint_to_workspace_draft", "Start Workspace draft from Blueprint",
         "Fill a draft from a published Blueprint: its services, agents, workflows, goals, rules, App "
         "and knowledge replace what the draft has. Use the draft's suggested_blueprint once the user "
         "chose to install it or customize from it; then continue_workspace_draft for any changes and "
         "finalize_workspace_draft. A paid Blueprint needs a completed purchase.",
         apply_blueprint_to_workspace_draft,
         properties={"draft_id": _DRAFT_ID,
                     "blueprint_id": string("Published Blueprint id, e.g. suggested_blueprint.id.")},
         required=("draft_id", "blueprint_id"), destructive=True),
    Tool("finalize_workspace_draft", "Create Workspace from draft",
         "Create the Workspace a ready draft describes: its services, agents, workflows, Knowledge "
         "and schedules. For a draft planned first (plan.phase plan with plan.ready true) this confirms "
         "the plan instead: Manor builds it in the background, which takes several minutes and spends "
         "credits, and creates the Workspace when the build is done; poll get_workspace_draft until "
         "finalized_workspace_id is set. If the draft turns on autonomous mode, the Workspace starts "
         "working right away. Counts against the team's Workspace limit.",
         finalize_workspace_draft,
         properties={"draft_id": _DRAFT_ID},
         required=("draft_id",), open_world=True),
]
