"""Server API (sandbox/servers.py): a Workspace's independent code server on this machine.

POST   /api/v1/servers/runs/{run_id}            one command in a server image (a migration), then gone
POST   /api/v1/servers/usage/collect             seconds each server ran since the last collection (billing)
POST   /api/v1/servers/{server_id}               start it (returns once healthy) or answer the running one
GET    /api/v1/servers/{server_id}               its status and what its channels refused
DELETE /api/v1/servers/{server_id}               stop it (sleep)
GET    /api/v1/servers/{server_id}/logs          the end of its output
*      /api/v1/servers/{server_id}/http/{path}   a request passed in to it, its answer passed back
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from sandbox.channels import parse_address, parse_gateway
from sandbox.servers import ServerError, Servers, ServerSettings
from sandbox_config import config

from .errors import error_body

router = APIRouter(prefix="/api/v1/servers", tags=["servers"])

_servers: Servers | None = None
MAX_REQUEST_BYTES = 10 * 1024 * 1024


def get_servers() -> Servers:
    global _servers
    if _servers is None:
        _servers = Servers(ServerSettings(
            shim_image=config.SHIM_IMAGE, channel_root=config.CHANNEL_ROOT, channel_volume=config.CHANNEL_VOLUME,
            database_address=parse_address(config.CHANNEL_DATABASE), idle_seconds=config.SERVER_IDLE_SECONDS,
            start_timeout_seconds=config.SERVER_START_TIMEOUT_SECONDS, image_keep=config.SERVER_IMAGE_KEEP,
            memory_max=config.SERVER_MEMORY_MAX, cpus_max=config.SERVER_CPUS_MAX,
            model_gateway=parse_gateway(config.CHANNEL_MODELS),
        ))
    return _servers


async def close_servers() -> None:
    if _servers is not None:
        await _servers.close()


def _refused(exc: ServerError) -> JSONResponse:
    extra = {"log": exc.log} if exc.log else None
    return JSONResponse(error_body(str(exc), exc.code, extra), status_code=exc.status_code)


class StartServer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image: str = Field(..., max_length=300)
    port: int = 8080
    env: dict[str, str] = Field(default_factory=dict)
    outbound: list[str] = Field(default_factory=list, max_length=20)
    database: bool = False
    health_path: str = Field("/", max_length=200)
    memory: str = Field("512m", max_length=10)
    cpus: float = Field(0.5, gt=0, le=16)
    # Its model channel's token (Manor's gateway); kept by the runner, never given to the container.
    model_token: str = Field("", max_length=4096)


@router.post("/usage/collect")
async def collect_server_usage():
    """Seconds each server ran since the last collection; counting starts again (the platform bills them)."""
    return {"usage": get_servers().collect_usage()}


@router.post("/{server_id}")
async def start_server(server_id: str, body: StartServer):
    try:
        server = await get_servers().start(server_id, **body.model_dump())
    except ServerError as exc:
        return _refused(exc)
    return server.view()


class RunOnce(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image: str = Field(..., max_length=300)
    command: str = Field(..., max_length=4000)
    env: dict[str, str] = Field(default_factory=dict)
    outbound: list[str] = Field(default_factory=list, max_length=20)
    database: bool = False
    timeout: int = Field(600, ge=5, le=3600)
    memory: str = Field("512m", max_length=10)
    cpus: float = Field(0.5, gt=0, le=16)


@router.post("/runs/{run_id}")
async def run_once(run_id: str, body: RunOnce):
    """One command in a server image with a server's isolation (a migration): its exit code and output."""
    try:
        return await get_servers().run_once(run_id, **body.model_dump())
    except ServerError as exc:
        return _refused(exc)


@router.get("/{server_id}")
async def get_server(server_id: str):
    try:
        return get_servers().get(server_id).view()
    except ServerError as exc:
        return _refused(exc)


@router.delete("/{server_id}")
async def stop_server(server_id: str):
    try:
        return (await get_servers().stop(server_id)).view()
    except ServerError as exc:
        return _refused(exc)


@router.get("/{server_id}/logs")
async def server_logs(server_id: str, tail: int = 200):
    try:
        servers = get_servers()
        return {"log": await servers.logs(servers.get(server_id), tail=max(1, min(int(tail), 2000)))}
    except ServerError as exc:
        return _refused(exc)


@router.api_route("/{server_id}/http/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
async def server_request(server_id: str, path: str, request: Request):
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_REQUEST_BYTES:
            return JSONResponse(error_body("The request is larger than 10 MB", "request_too_large"), status_code=413)
    target = "/" + path + (f"?{request.url.query}" if request.url.query else "")
    # The runner's own token stays here; everything else the caller sent goes in.
    headers = {k: v for k, v in request.headers.items() if k.lower() != "x-manor-sandbox-token"}
    try:
        status, answer_headers, chunks = await get_servers().request(server_id, request.method, target, headers, body)
    except ServerError as exc:
        return _refused(exc)
    media: Optional[str] = next((v for k, v in answer_headers if k.lower() == "content-type"), None)
    return StreamingResponse(chunks, status_code=status, media_type=media,
                             headers={k: v for k, v in answer_headers if k.lower() != "content-type"})
