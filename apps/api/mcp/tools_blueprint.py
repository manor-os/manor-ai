"""Workspace-as-code: export, validate, install, compare, promote and upgrade Blueprints.

Payloads travel as files through transfer slots (see ``transfers``), never
through tool arguments: an export returns a download URL, a local file is sent
with create_upload and referenced by its upload_id.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from apps.api.mcp import transfers
from apps.api.mcp.manor_api import ManorApiError
from apps.api.mcp.registry import (
    Tool, ToolContext, ToolError, boolean, obj, require, route, string, workspace_argument,
)
from apps.api.mcp.tools_workspace import _devops_enabled, _shell_quote

_WS = route("/api/v1/workspaces")
_SCRIPTS = Path(__file__).resolve().parents[3] / ".agents" / "skills" / "manor-workspace-blueprint" / "scripts"


@lru_cache(maxsize=None)
def _script(name: str):
    """The Blueprint skill's stdlib checkers, shared with the repository tooling."""
    spec = importlib.util.spec_from_file_location(f"manor_blueprint_{name}", _SCRIPTS / f"{name}.py")
    if spec is None or spec.loader is None:
        raise ToolError(f"Blueprint checker {name} is not installed on this server")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _canonical(payload: dict) -> bytes:
    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False).encode("utf-8") + b"\n"


async def _uploaded_bytes(ctx: ToolContext, upload_id: str) -> bytes:
    try:
        upload = await transfers.load_upload_for(upload_id, user_id=ctx.user_id, entity_id=ctx.entity_id)
    except ValueError as e:
        raise ToolError(str(e)) from None
    return upload.data


def _package_payload(data: bytes) -> tuple[dict, list]:
    """A package's payload and assets, placeholders intact (still validatable)."""
    from packages.core.blueprints.package import PackageError, unpack

    try:
        return unpack(data)
    except PackageError as e:
        raise ToolError(str(e)) from None


async def _uploaded_payload(ctx: ToolContext, upload_id: str) -> dict:
    return _payload_of(await _uploaded_bytes(ctx, upload_id))


def _payload_of(data: bytes) -> dict:
    from packages.core.blueprints.package import is_package

    if is_package(data):
        return _package_payload(data)[0]
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ToolError("the uploaded file is not JSON") from None
    if not isinstance(payload, dict):
        raise ToolError("a Blueprint payload is a JSON object")
    return payload


async def _export(ctx: ToolContext, args: dict, options: dict | None) -> dict:
    return await ctx.api.post(route(_WS + "/{workspace_id}/export-blueprint-payload", args), options or {})


def _summary(payload: dict) -> dict:
    manifest = payload.get("manifest") or {}
    recipe = payload.get("recipe") or {}
    embedded = payload.get("embedded") or {}
    counts = {
        f"{section}.{key}": len(value)
        for section, part in (("recipe", recipe), ("embedded", embedded))
        if isinstance(part, dict)
        for key, value in part.items() if isinstance(value, list) and value
    }
    return {
        "blueprint_version": payload.get("blueprint_version") or manifest.get("blueprint_version"),
        "title": manifest.get("title") or manifest.get("name"),
        "slug": manifest.get("slug"),
        "counts": counts,
    }


async def export_blueprint(ctx: ToolContext, args: dict) -> Any:
    source = args.get("format") == "source"
    if args.get("format") == "package" or source:
        data, _content_type = await ctx.api.download(
            route(_WS + "/{workspace_id}/export-blueprint-package", args),
            method="POST", json_body=args.get("export_options") or {},
            layout="source" if source else "package",
        )
        if len(data) > transfers.MAX_TRANSFER_BYTES:
            raise ToolError("the package is larger than a transfer slot; export it from the Workspace page instead")
        payload, assets = _package_payload(data)
        filename = args.get("filename") or ("blueprint" if source else "blueprint.manor")
        content_type = "application/gzip"
    else:
        payload, assets = await _export(ctx, args, args.get("export_options")), []
        data = _canonical(payload)
        filename = args.get("filename") or "blueprint.json"
        content_type = "application/json"
    slot = await transfers.create(
        kind=transfers.DOWNLOAD, user_id=ctx.user_id, entity_id=ctx.entity_id,
        filename=filename, content_type=content_type, data=data,
    )
    url = ctx.transfer_url(slot.id)
    command = f"curl -sS --fail -o {_shell_quote(filename)} {_shell_quote(url)}"
    if source:
        # Replace the directory only once the download succeeded, so removed
        # components leave no stale files; git shows what changed.
        folder, archive = _shell_quote(filename), _shell_quote(f"{filename}.manor.tmp")
        command = (
            f"curl -sS --fail -o {archive} {_shell_quote(url)} && rm -rf {folder} && mkdir -p {folder} "
            f"&& tar -xzf {archive} -C {folder} && rm {archive}"
        )
    return {
        "download_url": url,
        "command": command,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "expires_in_seconds": transfers.TRANSFER_TTL_SECONDS,
        "summary": _summary(payload),
        "assets": [{"name": asset.name, "size": len(asset.data), "mime_type": asset.mime_type} for asset in assets],
        "note": (
            "A source tree: one file per component, long text as .md. Commit the folder; to install, "
            f"validate or publish it, pack it with `tar -czf blueprint.manor -C {filename} .` and send that "
            "with create_upload."
            if source else
            "The export already passed the portable payload validator. Commit the file; "
            "re-export after every live change rather than hand-editing behaviour."
        ),
    }


async def configure_knowledge_starter(ctx: ToolContext, args: dict) -> Any:
    if "body_md" not in args:
        raise ToolError("'body_md' is required; use null to remove the initial template")
    return await ctx.api.put(
        route(_WS + "/{workspace_id}/blueprint-export/knowledge-documents/{document_id}/initial-template", args),
        {"body_md": args["body_md"]},
    )


async def validate_blueprint(ctx: ToolContext, args: dict) -> Any:
    from packages.core.blueprints.payload import PayloadError, validate_payload

    payload = await _uploaded_payload(ctx, require(args, "upload_id"))
    errors: list[str] = []
    try:
        validate_payload(payload)
    except PayloadError as e:
        errors.append(str(e))
    invariants = _script("check_blueprint").check(payload)
    preflight = None
    if not errors:
        preflight = await ctx.api.post(route("/api/v1/blueprints/install-payload-preflight"), {
            "payload": payload,
            "mode": args.get("mode") or "simulate",
            "variable_values": args.get("variable_values") or {},
        })
    return {
        "valid": not errors and not invariants,
        "payload_errors": errors,
        "invariant_errors": invariants,
        "install_preflight": preflight,
        "summary": _summary(payload),
    }


async def install_blueprint(ctx: ToolContext, args: dict) -> Any:
    upload_id = args.get("upload_id")
    source_id = args.get("source_workspace_id")
    if bool(upload_id) == bool(source_id):
        raise ToolError("pass exactly one of 'upload_id' (a local payload) or 'source_workspace_id'")
    body: dict[str, Any] = {
        "mode": args.get("mode") or "simulate",
        "workspace_name": args.get("workspace_name"),
        "variable_values": args.get("variable_values") or {},
        "create_missing_agents": bool(args.get("create_missing_agents", True)),
    }
    if upload_id:
        data = await _uploaded_bytes(ctx, upload_id)
        from packages.core.blueprints.package import is_package

        if is_package(data) and not args.get("preflight_only"):
            # The server writes the package's files into this team first.
            options = {key: value for key, value in body.items() if value is not None}
            return await ctx.api.request(
                "POST", route("/api/v1/blueprints/install-package"),
                files={"file": ("blueprint.manor", data, "application/gzip"),
                       "options": (None, json.dumps(options), "application/json")},
            )
        body["payload"] = _package_payload(data)[0] if is_package(data) else await _uploaded_payload(ctx, upload_id)
    else:
        # Same-account round trip: the server re-exports the source under its
        # locks and refuses a stale payload, so no paid raw-import is needed.
        options = args.get("export_options") or {}
        body["payload"] = await ctx.api.post(
            route(_WS + "/{source_workspace_id}/export-blueprint-payload", args), options,
        )
        body["workspace_source"] = {"workspace_id": source_id, "export_options": options}
    if args.get("preflight_only"):
        return await ctx.api.post(route("/api/v1/blueprints/install-payload-preflight"), {
            "payload": body["payload"], "mode": body["mode"], "variable_values": body["variable_values"],
        })
    return await ctx.api.post(route("/api/v1/blueprints/install-payload"), body)


async def _side(ctx: ToolContext, side: Any, name: str) -> dict:
    if not isinstance(side, dict) or bool(side.get("upload_id")) == bool(side.get("workspace_id")):
        raise ToolError(f"'{name}' needs exactly one of upload_id or workspace_id")
    if side.get("upload_id"):
        return await _uploaded_payload(ctx, side["upload_id"])
    return await _export(ctx, side, side.get("export_options"))


async def compare_blueprints(ctx: ToolContext, args: dict) -> Any:
    left = await _side(ctx, args.get("left"), "left")
    right = await _side(ctx, args.get("right"), "right")
    differences = _script("compare_roundtrip").compare(left, right)
    return {"equivalent": not differences, "differences": differences}


async def promote_workspace(ctx: ToolContext, args: dict) -> Any:
    unmet = await ctx.api.get(route(_WS + "/{workspace_id}/promote/preflight", args))
    if args.get("preflight_only"):
        return {"unmet": unmet}
    return await ctx.api.post(route(_WS + "/{workspace_id}/promote", args), {"force": bool(args.get("force", False))})


_UPGRADE_ITEM_FIELDS = ("key", "kind", "slug", "name", "action", "changes", "baseline_known", "compatibility_issues")


def _upgrade_summary(preview: dict, include_content: bool) -> dict:
    """The preview without each item's full before/after JSON unless asked."""
    items = preview.get("items") or []
    if not include_content:
        items = [{field: item[field] for field in _UPGRADE_ITEM_FIELDS if field in item} for item in items]
    return {**preview, "items": items}


async def preview_workspace_upgrade(ctx: ToolContext, args: dict) -> Any:
    body = {key: args[key] for key in ("target_version", "variable_values", "channel_config_ids") if args.get(key)}
    preview = await ctx.api.post(route(_WS + "/{workspace_id}/blueprint/upgrade/v3/preview", args), body)
    return _upgrade_summary(preview if isinstance(preview, dict) else {}, bool(args.get("include_content")))


async def apply_workspace_upgrade(ctx: ToolContext, args: dict) -> Any:
    if args.get("recommended"):
        body = {key: args[key] for key in ("target_version",) if args.get(key)}
        return await ctx.api.post(route(_WS + "/{workspace_id}/blueprint/upgrade/v3/recommended", args), body)
    body = {
        "expected_blueprint_fingerprint": require(args, "expected_blueprint_fingerprint"),
        "expected_plan_fingerprint": require(args, "expected_plan_fingerprint"),
        "configuration_resolutions": list(args.get("configuration_resolutions") or []),
        **{key: args[key] for key in ("target_version", "variable_values", "channel_config_ids") if args.get(key)},
    }
    return await ctx.api.post(route(_WS + "/{workspace_id}/blueprint/upgrade/v3", args), body)


async def revert_workspace_upgrade(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.post(route(_WS + "/{workspace_id}/blueprint/revert", args), {})


async def list_workspace_releases(ctx: ToolContext, args: dict) -> Any:
    return await ctx.api.get(route(_WS + "/{workspace_id}/blueprint/releases", args))


async def publish_workspace_release(ctx: ToolContext, args: dict) -> Any:
    data = await _uploaded_bytes(ctx, require(args, "upload_id"))
    form = {key: (None, "true" if args.get(key) else "false") for key in ("dry_run", "adopt")}
    if args.get("release_notes"):
        form["release_notes"] = (None, args["release_notes"])
    return await ctx.api.request(
        "POST", route(_WS + "/{workspace_id}/blueprint/releases", args),
        files={"file": ("blueprint", data, "application/octet-stream"), **form},
    )


def _refused(stage: str, error: ManorApiError, **done: Any) -> ToolError:
    """A deploy that stopped: which stage, the route's own answer, and what had already happened."""
    return ToolError(json.dumps({"deployed": False, "stage": stage, "status": error.status_code,
                                 "error": error.detail, **done}, default=str, ensure_ascii=False))


async def deploy_workspace(ctx: ToolContext, args: dict) -> Any:
    """Publish a Blueprint file as the Workspace's next release and update the Workspace to it, in one call.

    The same two steps as publish_workspace_release then apply_workspace_upgrade
    (recommended): the release is checked when it is published, and the update
    rehearses any structure change or service release on a copy of the data
    before it writes anything. check_only publishes nothing and changes
    nothing: it reports the release it would be and rehearses its runtime part.
    """
    data = await _uploaded_bytes(ctx, require(args, "upload_id"))
    check_only = bool(args.get("check_only"))
    form = {"dry_run": (None, "true" if check_only else "false"), "adopt": (None, "true" if args.get("adopt") else "false")}
    if args.get("release_notes"):
        form["release_notes"] = (None, args["release_notes"])
    try:
        release = await ctx.api.request(
            "POST", route(_WS + "/{workspace_id}/blueprint/releases", args),
            files={"file": ("blueprint", data, "application/octet-stream"), **form},
        )
    except ManorApiError as e:
        raise _refused("release", e) from None

    if check_only:
        recipe = _payload_of(data).get("recipe") or {}
        change = {key: value for key, value in (("migrations", recipe.get("database_migrations")),
                                                ("service", recipe.get("service"))) if value}
        rehearsal: Any = None
        if change:
            try:
                rehearsal = await ctx.api.post(route(_WS + "/{workspace_id}/rehearsals", args), change)
            except ManorApiError as e:
                if not (isinstance(e.detail, dict) and e.detail.get("code") == "no_database"):
                    raise _refused("rehearsal", e, release=release) from None
                rehearsal = {"passed": True, "summary": "The Workspace has no database of its own yet: nothing to rehearse on."}
            if not rehearsal.get("passed"):
                raise ToolError(json.dumps({"deployed": False, "check_only": True, "stage": "rehearsal",
                                            "release": release, "rehearsal": rehearsal}, default=str, ensure_ascii=False))
        return {"deployed": False, "check_only": True, "release": release, "rehearsal": rehearsal}

    try:
        applied = await ctx.api.post(route(_WS + "/{workspace_id}/blueprint/upgrade/v3/recommended", args),
                                     {"target_version": release["version"]})
    except ManorApiError as e:
        # The release stays on record: the Workspace shows it as an update and is otherwise unchanged.
        raise _refused("apply", e, release=release) from None
    return {"deployed": True, "release": release, "applied": applied}


_EXPORT_OPTIONS = obj(
    "ExportBlueprintPayloadRequest options: title, summary, description, usage_guide, tags, "
    "install_variables, include_* toggles (all default true), knowledge_pack_mode "
    "(skeleton | inline_text), knowledge_document_ids, server_mode for a Workspace with its own server "
    "(per_install, the default: each installing company gets its own server and database; author_hosted: "
    "everyone uses this Workspace's server, which the author runs and pays for, and each company's address "
    "reaches it with X-Manor-Company / X-Manor-Workspace headers), align_to_installed_release (default true: "
    "a Workspace installed from a release exports in that release's order, keeps its listing copy "
    "and channel requirements it never connected, and takes its title unless one is given, so a "
    "file in git changes only where the Workspace did).",
)
_UPLOAD_ID = string("upload_id of a payload (.json) or package (.manor) sent with create_upload.")
_SIDE = {
    "type": "object",
    "description": "{upload_id} for a local payload or {workspace_id, export_options?} for a live export.",
    "properties": {"upload_id": _UPLOAD_ID, "workspace_id": string("Workspace to export."),
                   "export_options": _EXPORT_OPTIONS},
}

_TARGET_VERSION = string("A listed release of the Workspace's own Blueprint to move to, newer or older "
                         "(see available_versions); omit for the latest.")
_UPGRADE_INPUTS = {
    "variable_values": obj("Install variable values, when the target release declares new ones."),
    "channel_config_ids": obj("Channel account ids by channel key, when the target release needs a channel."),
}

_UPGRADE_TOOLS = [
    Tool("preview_workspace_upgrade", "Preview Workspace upgrade",
         "Plan moving an installed Workspace to a release of its Blueprint (latest by default, or "
         "target_version, including an older one). Nothing changes. Returns every differing item with "
         "its action (update, keep_yours, customized, missing, unchanged), the installed and target "
         "versions, available_versions, version_change (the semver step and why), the changelog, "
         "setup preflight, active_runs (an open run blocks apply), waiting_runs (runs waiting only for a person's "
         "review or input: they do not block, keep their configuration, and block undo until they finish) and the two fingerprints "
         "apply needs. Machine-generated translations do not count as local component edits; "
         "human translations do. Items omit their full before/after content unless include_content=true.",
         preview_workspace_upgrade,
         properties={"workspace_id": string("Installed Workspace."), "target_version": _TARGET_VERSION,
                     **_UPGRADE_INPUTS,
                     "include_content": boolean("Include each item's current, new and baseline content.", False)},
         required=("workspace_id",), read_only=True, idempotent=True),
    Tool("apply_workspace_upgrade", "Apply Workspace upgrade",
         "Apply a reviewed preview: pass its blueprint_fingerprint and plan_fingerprint and one "
         "configuration_resolutions entry {key, resolution: keep_yours | use_blueprint} for every item "
         "whose action is not unchanged or customized (customized defaults to keep_yours). Changes the "
         "Workspace's agents, Skills, Flows and configuration; refused if anything changed since the "
         "preview or a run is open. Get the user's decision on each conflict first. "
         "recommended=true is the one-step update instead (no fingerprints or resolutions): every "
         "author change is taken and every edit the Workspace made itself is kept; a 409 "
         "upgrade_needs_review names what needs a person (active_runs, setup, variables). It also "
         "closes the update card the Workspace chat shows. One step can be undone with "
         "revert_workspace_upgrade. A reviewed update also refreshes the installed usage "
         "guide; undo restores the prior guide and refuses to overwrite later guide edits. A client who "
         "follows this Workspace never gets a release older than the one they have: going back to an older "
         "target_version, or any version still below what a client has, changes only this Workspace and is "
         "held from that client (deliveries_held, notices); going back also pauses updates from a provider "
         "this Workspace follows.",
         apply_workspace_upgrade,
         properties={"workspace_id": string("Installed Workspace."), "target_version": _TARGET_VERSION,
                     "expected_blueprint_fingerprint": string("blueprint_fingerprint from the preview."),
                     "expected_plan_fingerprint": string("plan_fingerprint from the preview."),
                     "configuration_resolutions": {
                         "type": "array", "description": "One choice per differing item.",
                         "items": {"type": "object", "required": ["key", "resolution"], "properties": {
                             "key": string("Item key from the preview."),
                             "resolution": {"enum": ["keep_yours", "use_blueprint"]}}}},
                     "recommended": boolean("Update in one step with the default choices; ignores the "
                                            "fingerprints and resolutions.", False),
                     **_UPGRADE_INPUTS},
         required=("workspace_id",), destructive=True),
    Tool("revert_workspace_upgrade", "Undo Workspace upgrade",
         "Put back what the most recent upgrade changed. Refused once the Workspace has been changed "
         "since that upgrade. New component restore points tolerate subsequent machine translations, "
         "but still protect human translations and private configuration; older restore points remain "
         "strict. To return to an older release later, preview it with target_version instead.",
         revert_workspace_upgrade,
         properties={"workspace_id": string("Installed Workspace.")},
         required=("workspace_id",), destructive=True),
    Tool("deploy_workspace", "Deploy Workspace",
         "One step from a Blueprint file to a running Workspace, for CI: publish the file (a .manor package "
         "or payload, sent with create_upload) as the next release of this Workspace's own package, then "
         "update the Workspace to it with the default choices (author changes taken, the Workspace's own "
         "edits kept), exactly as publish_workspace_release + apply_workspace_upgrade recommended=true. "
         "Structure changes and a new service release are rehearsed on a copy of the data first; nothing is "
         "written unless the rehearsal passes. On any refusal the result is an error naming the stage "
         "(release, rehearsal, apply), the reason (e.g. rehearsal_failed with its steps, upgrade_needs_review) "
         "and the release if it was published. check_only=true writes nothing: it reports the release the "
         "file would be and rehearses its structure changes and service. Works with an access key limited "
         "to this Workspace.",
         deploy_workspace,
         properties={"workspace_id": string("Workspace to deploy to."), "upload_id": _UPLOAD_ID,
                     "release_notes": string("What changed, shown with the release."),
                     "check_only": boolean("Report and rehearse only; publish and change nothing.", False),
                     "adopt": boolean("Give a Workspace with no package this one (first deploy).", False)},
         required=("workspace_id", "upload_id"), destructive=True),
    Tool("list_workspace_releases", "List Workspace releases",
         "The releases of an installed Workspace's Blueprint (newest first, with their changelog and which "
         "one is installed), its tags, its upgrade history (from and to version, who applied it, when, and "
         "whether it was undone) and can_revert: whether there is an upgrade to undo with "
         "revert_workspace_upgrade (it may still refuse one edited since). A Blueprint this Workspace cannot "
         "update from lists no releases. To move to an older release, preview it with preview_workspace_upgrade "
         "target_version and apply it with apply_workspace_upgrade. Needs management access to the Workspace.",
         list_workspace_releases,
         properties={"workspace_id": string("Installed Workspace.")},
         required=("workspace_id",), read_only=True, idempotent=True,
         available=_devops_enabled, workspace_refs=workspace_argument),
    Tool("publish_workspace_release", "Publish Workspace release",
         "Make a Blueprint file built in any environment (a .manor package or payload exported from "
         "local, staging or git) the next release of this Workspace's own package. Nothing in the "
         "Workspace changes: it then shows the update, which preview_workspace_upgrade / "
         "apply_workspace_upgrade take through the normal review. The version moves only when "
         "installable content changed. A Workspace with no package yet (built by hand or installed "
         "before packages) needs adopt=true: its components are matched to the file's and its current "
         "content becomes the merge base. dry_run=true returns the version step, reasons and, for an "
         "adoption, which components matched; run it first and show the user. awaiting_upgrade=true "
         "means the file is already a release this Workspace has not applied: go straight to "
         "preview_workspace_upgrade. A Workspace installed "
         "from a Marketplace listing or client delivery updates from there instead.",
         publish_workspace_release,
         properties={"workspace_id": string("Workspace to receive the release."), "upload_id": _UPLOAD_ID,
                     "release_notes": string("What changed, shown with the update."),
                     "dry_run": boolean("Report the release and matches; write nothing.", False),
                     "adopt": boolean("Give a Workspace with no package this one.", False)},
         # Records a release and, with adopt, links the Workspace; its content is unchanged.
         required=("workspace_id", "upload_id"), destructive=True, idempotent=True),
]

TOOLS = [
    Tool("configure_knowledge_starter", "Configure Knowledge starter",
         "Set explicit initial Markdown or CSV content for a Workspace Knowledge file. "
         "Blueprint export and client delivery use this initial template when that file is selected, "
         "while the working file and its runtime data remain unchanged. Pass body_md=null to remove "
         "the template. Requires Workspace management and document edit access; ordinary runtime "
         "artifacts remain excluded. Review the initial content before configuring it.",
         configure_knowledge_starter,
         properties={"workspace_id": string("Workspace owning the Knowledge file."),
                     "document_id": string("Exact Knowledge document id."),
                     "body_md": {"type": ["string", "null"], "description": "Explicit safe initial text, or null to remove the template."}},
         required=("workspace_id", "document_id", "body_md"), idempotent=True, destructive=True),
    Tool("export_blueprint", "Export Blueprint",
         "Export a Workspace's portable configuration as a validated Blueprint payload. Returns a "
         "30-minute download URL and a curl command that writes it to a file in your repo. "
         "format=package exports a .manor file that also carries the Workspace's own files its App "
         "and Skills point at (uploaded covers, motion covers, choice pictures and samples, Skill "
         "scripts and templates), so another account sees the same App; Knowledge files and run "
         "data never travel. format=source is the same package as a folder for git — one file per "
         "Workflow, Skill and Agent, prompts and other long text as .md — so people editing different "
         "components or paragraphs merge cleanly; the command replaces the folder. Every tool that takes "
         "an upload reads a packed folder (tar -czf blueprint.manor -C <folder> .).",
         export_blueprint,
         properties={"workspace_id": string("Workspace to export."),
                     "export_options": _EXPORT_OPTIONS,
                     "format": {"enum": ["json", "package", "source"], "default": "json",
                                "description": "json (a payload), package (.manor with its files) or "
                                               "source (that package as a folder for git)."},
                     "filename": string("Local file or, for source, folder name for the command; default "
                                        "blueprint.json, blueprint.manor or blueprint.")},
         required=("workspace_id",), read_only=True),
    Tool("validate_blueprint", "Validate Blueprint",
         "Validate an uploaded Blueprint payload or .manor package: portable-payload rules, cross-section invariants, "
         "and the install preflight (missing integrations, channels, variables). Validation shows "
         "shape and installability, not runtime parity; use compare_blueprints for that.",
         validate_blueprint,
         properties={"upload_id": _UPLOAD_ID,
                     "mode": {"enum": ["simulate", "live"], "default": "simulate"},
                     "variable_values": obj("Install variable values.")},
         required=("upload_id",), read_only=True, idempotent=True),
    Tool("install_blueprint", "Install Blueprint",
         "Install a Blueprint as a new Workspace in this team: from an uploaded payload or .manor "
         "package (its files are stored in this team first), or from "
         "source_workspace_id (a verified same-account round trip). mode=simulate (default) "
         "builds a sandboxed simulation Workspace; live creates a working one and may start "
         "configured automations that modify data, send messages, or call external services. Missing integrations stay declared and the Workspace asks its installer to connect them before that work runs. "
         "A Blueprint with its own service is rehearsed first, in both modes: the service starts on an empty "
         "database with the Blueprint's structure and its scenarios marked on_install run; a failure installs nothing and "
         "returns code rehearsal_failed with the failed step. "
         "preflight_only=true reports setup requirements without installing.",
         install_blueprint,
         properties={"upload_id": _UPLOAD_ID,
                     "source_workspace_id": string("Re-export this Workspace and install the result."),
                     "export_options": _EXPORT_OPTIONS,
                     "mode": {"enum": ["simulate", "live"], "default": "simulate"},
                     "workspace_name": string("Name of the new Workspace."),
                     "variable_values": obj("Install variable values."),
                     "create_missing_agents": boolean("Create agents the Blueprint needs.", True),
                     "preflight_only": boolean("Only report setup requirements.", False)},
         destructive=True, open_world=True),
    Tool("compare_blueprints", "Compare Blueprints",
         "Semantic round-trip comparison of two Blueprints (uploaded files or live exports), "
         "ignoring generated ids and timestamps. Use it to prove an installed Workspace matches "
         "the source, or to see what changed against the committed file.",
         compare_blueprints,
         properties={"left": _SIDE, "right": _SIDE},
         required=("left", "right"), read_only=True, idempotent=True),
    Tool("promote_workspace", "Promote Workspace",
         "Promote a simulation Workspace to live after its preflight passes. preflight_only=true "
         "lists unmet requirements; force=true promotes despite them.",
         promote_workspace,
         properties={"workspace_id": string("Simulation Workspace id."),
                     "preflight_only": boolean("Only list unmet requirements.", False),
                     "force": boolean("Promote despite unmet requirements.", False)},
         required=("workspace_id",), destructive=True),
    *_UPGRADE_TOOLS,
]
