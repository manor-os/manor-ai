"""Tool descriptors and per-call context for the Manor MCP endpoint."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable
from urllib.parse import quote, unquote

from starlette.requests import Request

from packages.core.services.oauth_provider_service import mcp_read_only

if TYPE_CHECKING:
    from apps.api.mcp.manor_api import ManorApi


class ToolError(Exception):
    """A failure the model should read and act on (returned with ``isError``)."""


@dataclass(frozen=True)
class ToolImage:
    """A tool result that is an image (MCP image content) with a short caption."""

    data: str  # base64
    mime_type: str
    text: str = ""


@dataclass
class ToolContext:
    api: ManorApi
    claims: dict
    request: Request

    @property
    def user_id(self) -> str:
        return str(self.claims["sub"])

    @property
    def entity_id(self) -> str:
        return str(self.claims["entity_id"])

    @property
    def read_only(self) -> bool:
        """The token grants ``mcp:read``: only read-only tools may run."""
        return mcp_read_only(self.claims)

    def transfer_url(self, transfer_id: str) -> str:
        from apps.api.routers.oauth_metadata import public_origin

        return f"{public_origin(self.request)}/api/v1/mcp/transfers/{transfer_id}"


Handler = Callable[[ToolContext, dict], Awaitable[Any]]


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    handler: Handler
    properties: dict = field(default_factory=dict)
    required: tuple[str, ...] = ()
    read_only: bool = False
    destructive: bool = False
    idempotent: bool = False
    open_world: bool = False
    # OAuth scopes the caller's token must carry (besides "mcp"); none for
    # Workspace-building tools.
    scopes: tuple[str, ...] = ()
    # Whether this caller has the tool at all (e.g. a feature flag). A tool it
    # lacks is neither listed nor callable, as if it did not exist.
    available: Callable[["ToolContext"], Awaitable[bool]] | None = None
    # The Workspaces a call's arguments name, for checking a Workspace-scoped
    # token (declared only; the dispatcher does not check it yet).
    # ``workspace_free`` tools touch no Workspace.
    workspace_refs: Callable[["ToolContext", dict], Awaitable[set[str]]] | None = None
    workspace_free: bool = False

    def allowed(self, ctx: ToolContext) -> bool:
        """Whether the token's scope reaches this tool (``read_only`` is the one source)."""
        return self.read_only or not ctx.read_only

    def descriptor(self) -> dict:
        schema: dict[str, Any] = {"type": "object", "properties": self.properties}
        if self.required:
            schema["required"] = list(self.required)
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": schema,
            "annotations": {
                "title": self.title,
                "readOnlyHint": self.read_only,
                "destructiveHint": self.destructive,
                "idempotentHint": self.idempotent,
                "openWorldHint": self.open_world,
            },
        }


def string(description: str, **extra: Any) -> dict:
    return {"type": "string", "description": description, **extra}


def boolean(description: str, default: bool | None = None) -> dict:
    schema: dict[str, Any] = {"type": "boolean", "description": description}
    if default is not None:
        schema["default"] = default
    return schema


def obj(description: str, **extra: Any) -> dict:
    return {"type": "object", "description": description, "additionalProperties": True, **extra}


def require(args: dict, name: str) -> Any:
    value = args.get(name)
    if value in (None, ""):
        raise ToolError(f"'{name}' is required")
    return value


async def workspace_argument(ctx: ToolContext, args: dict) -> set[str]:
    """The one Workspace a tool's ``workspace_id`` names (a ``workspace_refs`` resolver)."""
    value = args.get("workspace_id")
    return {str(value)} if value else set()


# The in-process transport decodes the path before routing, so a "/" would reach a
# different route: an id is one path segment (and not a dot segment) or it is refused.
_PATH_ID = re.compile(r"(?!\.+$)[A-Za-z0-9_.:-]+")
# A name people choose (a run input's key, a job's key) may hold any other
# character that cannot end its segment; it is percent-encoded into the path.
_PATH_NAME = re.compile(r"(?!\.+$)[^/\\?#%]+")
_PATH_SEGMENT = re.compile(r"(?:[A-Za-z0-9_.:~-]|%[0-9A-F]{2})+")
_PLACEHOLDER = re.compile(r"\{(\w+)(:name)?\}")
# Never a literal segment of a route, so it stands for "some id" (see ManorApi).
_ANY_ID = "-"

# The tool that lists each kind of id, for the refusal.
_LISTED_BY = {
    "workspace_id": "list_workspaces", "client_id": "list_clients", "delivery_id": "list_client_deliveries",
    "task_id": "list_tasks", "document_id": "list_knowledge", "run_id": "run_workflow",
    "conversation_id": "list_conversations", "change_id": "list_workspace_changes",
    "workflow_id": "list_workspace_flows",
}


def require_path_id(args: dict, name: str, *, listed_by: str | None = None) -> str:
    """A required id that goes into a route path, from the ``listed_by`` tool."""
    value = str(require(args, name))
    if not _PATH_ID.fullmatch(value):
        raise ToolError(f"{name} must be an id returned by {listed_by or 'a Manor tool'}")
    return value


def _is_one_segment(text: str) -> bool:
    return text.isprintable() and _PATH_NAME.fullmatch(text) is not None


def _path_name(args: dict, name: str) -> str:
    value = require(args, name)
    if not isinstance(value, str) or not _is_one_segment(value):
        raise ToolError(f"{name} must be one name, without / \\ ? # or %")
    return quote(value, safe="")


class RoutePath(str):
    """A REST path that is exactly the segments it shows; the only kind ManorApi sends."""

    names: tuple[str, ...]  # the arguments in it
    shape: str  # the same path with any id in their place

    def __new__(cls, path: str, *, names: tuple[str, ...] = (), shape: str | None = None) -> RoutePath:
        root, *segments = path.split("/")
        if root or not segments or not all(
            _PATH_SEGMENT.fullmatch(segment) and _is_one_segment(unquote(segment)) for segment in segments
        ):
            raise ToolError("that id cannot be part of a Manor path")
        built = super().__new__(cls, path)
        built.names, built.shape = names, shape or path
        return built


def route(template: str, args: dict | None = None) -> RoutePath:
    """The path of a REST route, with ``{argument}`` filled from the tool's arguments.

    ``{workspace_id}`` takes an id and ``{input_key:name}`` a name people chose.
    A value is always one segment of the path: anything else is refused before a
    request is sent. Never format a value into ``template``; a query goes in the
    API call's parameters.
    """
    args = args or {}

    def fill(match: re.Match) -> str:
        name, is_name = match.groups()
        return _path_name(args, name) if is_name else require_path_id(args, name, listed_by=_LISTED_BY.get(name))

    return RoutePath(
        _PLACEHOLDER.sub(fill, template),
        names=tuple(match[1] for match in _PLACEHOLDER.finditer(template)),
        shape=_PLACEHOLDER.sub(_ANY_ID, template),
    )
