"""Build API (sandbox/builder.py), served only by a runner configured as a builder.

PUT  /api/v1/builds/{build_id}/source   the source as a .tar.gz request body
POST /api/v1/builds/{build_id}          start it: {"tag": "repo:tag", "dockerfile": "Dockerfile"}
GET  /api/v1/builds/{build_id}          status, image, refused hosts, the end of the log
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from sandbox.builder import BuildError, Builder, BuildSettings
from sandbox_config import config

from .errors import error_body

router = APIRouter(prefix="/api/v1/builds", tags=["builds"])

_builder: Builder | None = None


def builder_settings() -> BuildSettings:
    return BuildSettings(
        image=config.BUILDER_IMAGE, allow=list(config.BUILD_ALLOW), channel_root=config.CHANNEL_ROOT,
        channel_volume=config.CHANNEL_VOLUME, push=config.BUILD_PUSH,
        source_max_bytes=config.BUILD_SOURCE_MAX_MB * 1024 * 1024,
        unpacked_max_bytes=config.BUILD_UNPACKED_MAX_MB * 1024 * 1024,
        image_max_bytes=config.BUILD_IMAGE_MAX_MB * 1024 * 1024,
        timeout_seconds=config.BUILD_TIMEOUT_SECONDS, max_concurrent=config.BUILD_MAX_CONCURRENT,
        memory=config.BUILD_MEMORY, cpus=config.BUILD_CPUS,
    )


def get_builder() -> Builder:
    global _builder
    if not config.BUILDER_ENABLED:
        raise BuildError("This machine does not build images", code="builder_disabled", status_code=404)
    if _builder is None:
        _builder = Builder(builder_settings())
    return _builder


async def close_builder() -> None:
    if _builder is not None:
        await _builder.close()


def _refused(exc: BuildError) -> JSONResponse:
    return JSONResponse(error_body(str(exc), exc.code), status_code=exc.status_code)


class StartBuild(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tag: str = Field(..., max_length=300)
    dockerfile: str = Field("Dockerfile", max_length=300)


@router.put("/{build_id}/source")
async def put_source(build_id: str, request: Request):
    try:
        build = await get_builder().receive_source(build_id, request.stream())
    except BuildError as exc:
        return _refused(exc)
    return build.view()


@router.post("/{build_id}")
async def start_build(build_id: str, body: StartBuild):
    try:
        build = await get_builder().start(build_id, tag=body.tag, dockerfile=body.dockerfile)
    except BuildError as exc:
        return _refused(exc)
    return build.view()


@router.get("/{build_id}")
async def get_build(build_id: str):
    try:
        return get_builder().get(build_id).view()
    except BuildError as exc:
        return _refused(exc)
