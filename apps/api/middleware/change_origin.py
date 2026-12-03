"""Scope the change origin to one request (see packages/core/change_origin)."""
from __future__ import annotations

from starlette.types import ASGIApp, Receive, Scope, Send

from packages.core.change_origin import request_origin_scope


class ChangeOriginScopeMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        with request_origin_scope():
            await self.app(scope, receive, send)
