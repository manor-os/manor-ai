"""Deliver a finished Workspace to a customer through the client-delivery contract."""
from __future__ import annotations

from typing import Any

from apps.api.mcp.registry import Tool, ToolContext, ToolError, require, route, string
from apps.api.mcp.tools_blueprint import _uploaded_bytes


async def list_clients(ctx: ToolContext, args: dict) -> Any:
    result = await ctx.api.get(route("/api/v1/clients"), search=args.get("search"), limit=50, offset=0)
    clients = []
    for client in result.get("items", []):
        contacts = await ctx.api.get(route("/api/v1/clients/{id}/contacts", client))
        clients.append({
            "id": client.get("id"),
            "name": client.get("name"),
            "email": client.get("email"),
            "status": client.get("status"),
            "contacts": contacts,
        })
    return {"total": result.get("total"), "clients": clients}


async def deliver_to_client(ctx: ToolContext, args: dict) -> Any:
    body = {
        "contact_id": require(args, "contact_id"),
        "workspace_id": require(args, "workspace_id"),
        "phase": args.get("phase") or "trial",
    }
    if args.get("knowledge_document_ids"):
        body["knowledge_document_ids"] = args["knowledge_document_ids"]
    if "auto_follow" in args:
        body["auto_follow"] = args["auto_follow"]
    return await ctx.api.post(route("/api/v1/clients/{client_id}/deliveries", args), body)


async def list_client_deliveries(ctx: ToolContext, args: dict) -> Any:
    limit, offset = args.get("limit"), args.get("offset")
    if args.get("client_id"):
        if limit is not None or offset is not None:
            raise ToolError("limit and offset page the list across all clients; one client's list is never cut")
        return await ctx.api.get(route("/api/v1/clients/{client_id}/deliveries", args))
    rows, headers = await ctx.api.get_with_headers(route("/api/v1/client-deliveries"), limit=limit, offset=offset)
    has_more = headers.get("X-Has-More") == "true"
    return {
        "deliveries": rows,
        "has_more": has_more,
        "next_offset": int(offset or 0) + len(rows) if has_more else None,
    }


async def publish_delivery_update(ctx: ToolContext, args: dict) -> Any:
    if args.get("upload_id"):
        if args.get("knowledge_document_ids") is not None:
            raise ToolError("knowledge_document_ids selects from the source Workspace; a file carries its own Knowledge")
        data = await _uploaded_bytes(ctx, args["upload_id"])
        form = {"dry_run": (None, "true" if args.get("dry_run") else "false")}
        if args.get("release_notes"):
            form["release_notes"] = (None, args["release_notes"])
        return await ctx.api.request(
            "POST", route("/api/v1/clients/{client_id}/deliveries/{delivery_id}/publish-update-file", args),
            files={"file": ("blueprint", data, "application/octet-stream"), **form},
        )
    body = {key: args[key] for key in ("knowledge_document_ids", "release_notes") if args.get(key) is not None}
    if args.get("dry_run"):
        body["dry_run"] = True
    return await ctx.api.post(
        route("/api/v1/clients/{client_id}/deliveries/{delivery_id}/publish-update", args), body,
    )


_CLIENT_ID = string("Client id from list_clients.")


async def set_delivery_auto_sync(ctx: ToolContext, args: dict) -> Any:
    if args.get("workspace_id"):
        if args.get("client_id") or args.get("delivery_id"):
            raise ToolError("Choose the customer workspace_id or the provider client_id and delivery_id")
        path = route("/api/v1/workspaces/{workspace_id}/delivery-auto-sync", args)
    else:
        path = route("/api/v1/clients/{client_id}/deliveries/{delivery_id}/auto-sync", args)
    return await ctx.api.put(path, {key: args[key] for key in ("enabled", "source_managed") if key in args})

TOOLS = [
    Tool("list_clients", "List clients",
         "Your team's clients (customers) and their contacts: who a Workspace can be delivered to.",
         list_clients, properties={"search": string("Filter by name or email.")},
         read_only=True, idempotent=True),
    Tool("deliver_to_client", "Deliver Workspace to client",
         "Deliver a copy of a Workspace to a client contact and email them an invitation. "
         "phase=trial (default) installs it paused for the client to try and accept; delivered "
         "hands it over. The client must accept the invite; nothing runs in their team before that.",
         deliver_to_client,
         properties={"client_id": _CLIENT_ID,
                     "contact_id": string("Contact who receives the invitation."),
                     "workspace_id": string("Workspace to deliver."),
                     "phase": {"enum": ["trial", "delivered"], "default": "trial"},
                     "auto_follow": {"type": "boolean", "default": True,
                                     "description": "Offer automatic source updates, subject to customer consent and live maintenance access."},
                     "knowledge_document_ids": {"type": "array", "items": {"type": "string"},
                                                "description": "Knowledge documents to include."}},
         required=("client_id", "contact_id", "workspace_id"), destructive=True, open_world=True),
    Tool("list_client_deliveries", "List client deliveries",
         "Workspace deliveries: phase, invitation and acceptance state, maintenance requests. Pass "
         "client_id for everything delivered to one client, including revoked invitations, as a plain "
         "list. Omit it for live deliveries across all clients, limited to Workspaces you manage, each "
         "with client_name, newest first, one page at a time: the result is {deliveries, has_more, "
         "next_offset}. While has_more is true there are more; call again with offset=next_offset "
         "before treating the list as complete.",
         list_client_deliveries,
         properties={"client_id": _CLIENT_ID,
                     "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100,
                               "description": "Page size. Only without client_id."},
                     "offset": {"type": "integer", "minimum": 0, "default": 0,
                                "description": "Rows to skip: next_offset from the previous page. "
                                               "Only without client_id."}},
         read_only=True, idempotent=True),
    Tool("publish_delivery_update", "Publish delivery update",
         "Send the delivery its next release: the source Workspace's current configuration, or with "
         "upload_id a Blueprint built elsewhere (a .manor package or payload merged in git, or exported "
         "from staging; start it from the delivery's current release so components match). "
         "When automatic following is enabled, a durable background job applies the release, waits for "
         "active tasks and preserves customer edits. Otherwise the customer receives an update card. "
         "A pending invitation installs the new release when accepted. The version moves only when installable content changed. "
         "dry_run=true returns the version, step (patch/minor/major), reasons and changed components "
         "without sending; run it first and show the user.",
         publish_delivery_update,
         properties={"client_id": _CLIENT_ID,
                     "delivery_id": string("Delivery id from list_client_deliveries."),
                     "upload_id": string("Blueprint file (.manor or .json) sent with create_upload; "
                                         "omit to re-export the source Workspace."),
                     "dry_run": {"type": "boolean", "default": False,
                                 "description": "Report what the customer would get; send nothing."},
                     "knowledge_document_ids": {"type": "array", "items": {"type": "string"},
                                                "description": "Knowledge documents to include; "
                                                               "omit to keep the delivery's current selection."},
                     "release_notes": string("What changed, shown to the customer with the update.")},
         # Replaces the offered release and may schedule an authorized customer upgrade.
         required=("client_id", "delivery_id"), destructive=True, idempotent=True),
    Tool("set_delivery_auto_sync", "Set automatic delivery updates",
         "Enable, pause or resume durable following of a delivery's source Workspace. "
         "Provider managers use client_id and delivery_id; customer managers use workspace_id. "
         "Only the customer can consent to ongoing updates after a historical trial or undo their own pause. "
         "Live maintenance access is required; enabling never grants access. Reverting an upgrade pauses following. "
         "Configuration sync does not require runtime integrations or bind customer channel accounts. "
         "List deliveries to inspect pending, waiting, needs_attention, failed or synced state.",
         set_delivery_auto_sync, properties={
             "client_id": _CLIENT_ID, "delivery_id": string("Provider delivery id."),
             "workspace_id": string("Customer Workspace; do not combine with client_id/delivery_id."),
             "enabled": {"type": "boolean"},
             "source_managed": {"type": "boolean", "description": "Installed trials only: replace local agent, workflow, skill and app-view definitions with the pinned source. Omit to preserve the policy."},
         }, required=("enabled",), destructive=True, idempotent=True),
]
