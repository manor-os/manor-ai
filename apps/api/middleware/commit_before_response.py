"""Commit a request's database session as its response starts.

FastAPI ends ``get_db`` only after the whole response has been sent, so a
transaction (with its row locks and its database admission slot) stayed open
while the body went out, and a commit that failed came after a success had
already been reported. Responses whose length is known (JSON, files) are
complete when they start, so their session commits first; a failed commit
becomes the error response. Streams (SSE, exports) have no Content-Length and
may keep using the session while they run, so they keep the original
commit-after-response behaviour.
"""
from __future__ import annotations

import logging

from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from packages.core.database import request_db_sessions

logger = logging.getLogger(__name__)


class CommitBeforeResponseMiddleware:
    """Innermost middleware: it must run in the task that owns the session."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        sessions: list = []
        token = request_db_sessions.set(sessions)
        replaced = False

        async def send_after_commit(message: Message) -> None:
            nonlocal replaced
            if replaced:
                # The original response was swapped for the commit failure.
                return
            if (
                message["type"] == "http.response.start"
                and sessions
                and "content-length" in Headers(raw=message.get("headers") or [])
            ):
                try:
                    for session in sessions:
                        if session.in_transaction():
                            await session.commit()
                except Exception as exc:
                    replaced = True
                    for session in sessions:
                        try:
                            await session.rollback()
                        except Exception:
                            logger.exception("commit_before_response_rollback_failed")
                    from apps.api.middleware_core import generic_error_handler

                    response = await generic_error_handler(Request(scope), exc)
                    await response(scope, receive, send)
                    return
            await send(message)

        try:
            await self.app(scope, receive, send_after_commit)
        finally:
            request_db_sessions.reset(token)
