"""
Production middleware for Manor AI API.

Provides: request ID tracing, structured request logging,
error handling, and in-memory rate limiting.
"""
from __future__ import annotations

import contextvars
import hashlib
import logging
import os
import re
import time
import traceback
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from typing import Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import FastAPI, Request, Response, WebSocket
from asyncpg import PostgresError
from fastapi.exceptions import HTTPException
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.datastructures import Headers, MutableHeaders, QueryParams
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from sqlalchemy.exc import DBAPIError, TimeoutError as SQLAlchemyTimeoutError

from apps.api.chat_stream_routes import is_chat_stream_path
from apps.api.websocket_backpressure import close_for_backpressure
from packages.core.i18n import set_locale, SUPPORTED_LOCALES
from packages.core.service_role import SERVICE_ROLE_API, SERVICE_ROLE_CHAT, normalize_service_role
from packages.core.database_runtime import DatabaseFailureKind, database_request_id

logger = logging.getLogger(__name__)

_SECRET_RE = re.compile(
    r"(?i)\b("
    r"authorization|bearer|token|access_token|refresh_token|api[_-]?key|"
    r"password|secret|client_secret"
    r")\b\s*[:=]\s*([^\s&\"']+)"
)
_EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)

# ── Context var for request ID (accessible from services/loggers) ──
request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "request_id", default=""
)

# ── Configuration ──
RATE_LIMIT_PER_MINUTE = int(os.getenv("RATE_LIMIT_PER_MINUTE", "100"))
_RATE_LIMIT_ENABLED = os.getenv("RATE_LIMIT_ENABLED", "").lower() in ("1", "true", "yes")
DEPLOYMENT_MODE = os.getenv("DEPLOYMENT_MODE", "oss")
_HSTS_MAX_AGE = max(0, int(os.getenv("HSTS_MAX_AGE_SECONDS", "31536000")))
_HSTS_INCLUDE_SUBDOMAINS = os.getenv(
    "HSTS_INCLUDE_SUBDOMAINS", "false",
).strip().lower() in {"1", "true", "yes", "on"}
_HEALTH_PATHS = {"/health", "/health/"}
# Path prefixes the per-IP limiter skips because they authenticate and bound
# every request themselves.
# The in-sandbox manor CLI is authenticated per command (a short-lived token
# minted for one execution, revoked when it ends) and every sandbox of every
# user on a runner shares that runner's egress IP: per-IP limiting would let
# one user's busy commands starve everyone else's CLI calls.
_RATE_LIMIT_EXEMPT_PREFIXES: tuple[str, ...] = ("/api/v1/sandbox-cli/",)


def _is_rate_limit_exempt(path: str) -> bool:
    return bool(_RATE_LIMIT_EXEMPT_PREFIXES) and path.startswith(_RATE_LIMIT_EXEMPT_PREFIXES)


def _is_streaming(request: Request) -> bool:
    return _is_stream_path(request.url.path)


def _is_stream_path(path: str) -> bool:
    # Chat streams skip the request ID headers, request log and locale here.
    # Keep this tied to the chat role guard so every manor-chat SSE path skips them.
    return _is_chat_stream_role_guard_path(path)


def _env_bool(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _is_chat_stream_role_guard_path(path: str) -> bool:
    return is_chat_stream_path(path)


class ChatStreamRoleGuardMiddleware:
    """Reject routed stream traffic if it reaches a non-chat service role.

    This is pure ASGI middleware rather than BaseHTTPMiddleware so it can
    short-circuit before auth dependencies without wrapping successful SSE
    responses.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        is_chat_stream = (
            scope.get("type") == "http"
            and _is_chat_stream_role_guard_path(scope.get("path") or "")
        )
        role = normalize_service_role(os.getenv("MANOR_SERVICE_ROLE"))
        if (
            is_chat_stream
            and _env_bool("CHAT_STREAM_REQUIRE_CHAT_ROLE")
            and role != SERVICE_ROLE_CHAT
        ):
            response = JSONResponse(
                status_code=503,
                content={
                    "detail": "Chat stream endpoint must be served by manor-chat",
                },
                headers={"Retry-After": "1"},
            )
            await response(scope, receive, send)
            return

        smoke_role: bytes | None = None
        if is_chat_stream and role == SERVICE_ROLE_CHAT and _has_header(scope, b"x-manor-smoke", b"chat-route"):
            smoke_role = b"chat"
        elif role == SERVICE_ROLE_API and _has_header(scope, b"x-manor-smoke", b"api-route"):
            smoke_role = b"api"

        if smoke_role:
            await self.app(scope, receive, _send_with_role_header(send, smoke_role))
            return

        await self.app(scope, receive, send)


def _has_header(scope, name: bytes, expected_value: bytes) -> bool:
    for header_name, header_value in scope.get("headers") or []:
        if header_name.lower() == name and header_value.lower() == expected_value:
            return True
    return False


def _send_with_role_header(send, role: bytes):
    async def send_with_role_header(message):
        if message.get("type") == "http.response.start":
            headers = list(message.get("headers") or [])
            headers.append((b"x-manor-service-role", role))
            message = {**message, "headers": headers}
        await send(message)

    return send_with_role_header

# ---------------------------------------------------------------------------
# Request ID Middleware
# ---------------------------------------------------------------------------

def _on_response_start(send: Send, edit: Callable[[Message], None]) -> Send:
    """``send`` that lets ``edit`` see (and change) the response's status line."""
    async def send_edited(message: Message) -> None:
        if message["type"] == "http.response.start":
            edit(message)
        await send(message)

    return send_edited


class RequestIDMiddleware:
    """Attach a unique request ID to every request/response.

    The HTTP middleware here is plain ASGI: each Starlette
    ``BaseHTTPMiddleware`` layer ran the rest of the request in its own task
    with memory streams, about 0.2ms of CPU per layer on every request.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        rid = Headers(scope=scope).get("x-request-id") or uuid.uuid4().hex
        request_id_var.set(rid)
        scope.setdefault("state", {})["request_id"] = rid
        token = database_request_id.set(rid[:128])
        try:
            if _is_stream_path(scope["path"]):
                await self.app(scope, receive, send)
                return

            def add_ids(message: Message) -> None:
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = rid
                headers["X-API-Version"] = "0.3.0"

            await self.app(scope, receive, _on_response_start(send, add_ids))
        finally:
            database_request_id.reset(token)


class SecurityHeadersMiddleware:
    """Apply a conservative browser baseline to API responses."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]

        def add_baseline(message: Message) -> None:
            headers = MutableHeaders(scope=message)
            headers.setdefault("X-Content-Type-Options", "nosniff")
            # A response whose own CSP names frame-ancestors has decided who may
            # frame it; a blanket DENY would contradict that choice (and win in
            # browsers that only understand X-Frame-Options).
            if "frame-ancestors" not in headers.get("Content-Security-Policy", "").lower():
                headers.setdefault("X-Frame-Options", "DENY")
            headers.setdefault("Referrer-Policy", "no-referrer")
            headers.setdefault(
                "Permissions-Policy",
                "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
            )
            if not path.startswith(("/api/docs", "/api/redoc", "/api/openapi.json")):
                headers.setdefault(
                    "Content-Security-Policy",
                    "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
                )
            if DEPLOYMENT_MODE.strip().lower() == "cloud":
                hsts_value = f"max-age={_HSTS_MAX_AGE}"
                if _HSTS_INCLUDE_SUBDOMAINS:
                    hsts_value += "; includeSubDomains"
                headers.setdefault(
                    "Strict-Transport-Security",
                    hsts_value,
                )

        await self.app(scope, receive, _on_response_start(send, add_baseline))


# ---------------------------------------------------------------------------
# Request Logging Middleware
# ---------------------------------------------------------------------------

class RequestLoggingMiddleware:
    """Log method, path, status, and time to the response's status line."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path") or ""
        if scope["type"] != "http" or path in _HEALTH_PATHS or _is_stream_path(path):
            await self.app(scope, receive, send)
            return

        start = time.perf_counter()

        def log(message: Message) -> None:
            duration_ms = (time.perf_counter() - start) * 1000
            logger.info(
                "%s %s -> %d (%.0fms) [%s]",
                scope["method"],
                path,
                message["status"],
                duration_ms,
                (scope.get("state") or {}).get("request_id", ""),
            )

        await self.app(scope, receive, _on_response_start(send, log))


# ---------------------------------------------------------------------------
# Rate Limiting (sliding window, in-memory)
# ---------------------------------------------------------------------------

_buckets: dict[str, list[float]] = defaultdict(list)
_last_cleanup: float = 0.0
_CLEANUP_INTERVAL = 60.0  # seconds between full sweeps


def _client_ip(request: Request) -> str:
    from apps.api.middleware.rate_limit import client_ip

    return client_ip(request)


def _cleanup_buckets(now: float, window: float = 60.0) -> None:
    """Remove expired entries across all IPs."""
    expired_ips = []
    for ip, timestamps in _buckets.items():
        _buckets[ip] = [t for t in timestamps if now - t < window]
        if not _buckets[ip]:
            expired_ips.append(ip)
    for ip in expired_ips:
        del _buckets[ip]


# ---------------------------------------------------------------------------
# Locale Detection Middleware
# ---------------------------------------------------------------------------

def _parse_accept_language(header: str) -> str:
    """Extract the best matching locale from an Accept-Language header value."""
    if not header:
        return "en"
    # Parse tags like "zh-CN,zh;q=0.9,en;q=0.8" — pick highest-q supported locale
    best_locale = "en"
    best_q = 0.0
    for part in header.split(","):
        part = part.strip()
        if not part:
            continue
        if ";q=" in part:
            tag, q_str = part.split(";q=", 1)
            try:
                q = float(q_str.strip())
            except ValueError:
                q = 0.0
        else:
            tag = part
            q = 1.0
        # Normalise: "zh-CN" -> "zh", "en-US" -> "en"
        lang = tag.strip().split("-")[0].lower()
        if lang in SUPPORTED_LOCALES and q > best_q:
            best_q = q
            best_locale = lang
    return best_locale


class LocaleMiddleware:
    """Detect request locale from query param, header, or Accept-Language.

    Priority: ?lang= > X-Language header > Accept-Language header > "en"
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or _is_stream_path(scope["path"]):
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        # 1. Query param
        lang = QueryParams(scope.get("query_string", b"")).get("lang", "").strip().lower()
        if lang and lang in SUPPORTED_LOCALES:
            set_locale(lang)
        else:
            # 2. Custom header
            x_lang = headers.get("x-language", "").strip().lower()
            if x_lang and x_lang in SUPPORTED_LOCALES:
                set_locale(x_lang)
            else:
                # 3. Accept-Language
                accept = headers.get("accept-language", "")
                set_locale(_parse_accept_language(accept))

        await self.app(scope, receive, send)


class RateLimitMiddleware:
    """Simple per-IP sliding-window rate limiter.

    Disabled by default. Enable with RATE_LIMIT_ENABLED=true in environment.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        response = self._limited(Request(scope))
        if response is not None:
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)

    @staticmethod
    def _limited(request: Request) -> Response | None:
        """The 429 response for a request over its IP's limit, else None."""
        if (
            not _RATE_LIMIT_ENABLED
            or request.url.path in _HEALTH_PATHS
            or _is_streaming(request)
            or _is_rate_limit_exempt(request.url.path)
        ):
            return None

        from apps.api.middleware.rate_limit import (
            CHAT_RATE_LIMIT_ENABLED,
            authenticated_user_id,
        )

        # Signed-in requests are bounded by their own per-user buckets, shared
        # across pods. Counting them again against a per-pod IP bucket throttles
        # one user's open tabs and everyone behind the same office NAT.
        if CHAT_RATE_LIMIT_ENABLED and authenticated_user_id(request):
            return None

        global _last_cleanup
        now = time.time()
        window = 60.0

        # Periodic cleanup
        if now - _last_cleanup > _CLEANUP_INTERVAL:
            _cleanup_buckets(now, window)
            _last_cleanup = now

        ip = _client_ip(request)
        timestamps = _buckets[ip]
        # Trim this IP's old entries
        _buckets[ip] = [t for t in timestamps if now - t < window]

        if len(_buckets[ip]) >= RATE_LIMIT_PER_MINUTE:
            oldest = min(_buckets[ip])
            retry_after = int(window - (now - oldest)) + 1
            rid = getattr(request.state, "request_id", "")
            return JSONResponse(
                status_code=429,
                content={
                    "error": "Too Many Requests",
                    "detail": f"Rate limit of {RATE_LIMIT_PER_MINUTE} requests per minute exceeded.",
                    "request_id": rid,
                },
                headers={"Retry-After": str(retry_after), "X-Request-ID": rid},
            )

        _buckets[ip].append(now)
        return None


# ---------------------------------------------------------------------------
# Error Handlers (registered as exception handlers, not middleware)
# ---------------------------------------------------------------------------

async def http_error_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """Preserve HTTPException status/detail in structured JSON."""
    rid = getattr(request.state, "request_id", request_id_var.get(""))
    auth_busy = (
        exc.status_code == 503 and isinstance(exc.detail, dict)
        and exc.detail.get("code") == "worker_auth_busy"
    )
    if auth_busy:
        # CPU admission is expected backpressure. Persisting an ErrorEvent here
        # would consume the DB slot that authentication deliberately released.
        logger.warning("worker_auth_busy request_id=%s", rid)
    elif exc.status_code >= 500:
        await _record_server_error(request, exc, rid, status_code=exc.status_code, handled=True)
    detail = exc.detail
    error_msg = detail if isinstance(detail, str) else (detail.get("message", str(detail)) if isinstance(detail, dict) else str(detail))
    headers = dict(exc.headers or {})
    headers["X-Request-ID"] = rid
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": error_msg,
            "detail": detail,
            "request_id": rid,
        },
        headers=headers,
    )


async def validation_error_handler(request: Request, exc: ValidationError) -> JSONResponse:
    """Return 422 with field-level Pydantic errors."""
    rid = getattr(request.state, "request_id", request_id_var.get(""))
    return JSONResponse(
        status_code=422,
        content={
            "error": "Validation Error",
            "detail": exc.errors(),
            "request_id": rid,
        },
        headers={"X-Request-ID": rid},
    )


async def generic_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Catch-all for unhandled exceptions — no stack traces in production."""
    if DatabaseFailureKind.from_exception(exc) is not None:
        return await database_busy_handler(request, exc)
    rid = getattr(request.state, "request_id", request_id_var.get(""))
    stack = traceback.format_exc()
    logger.error(
        "Unhandled exception [%s]: %s\n%s",
        rid,
        exc,
        stack,
    )
    await _record_server_error(request, exc, rid, status_code=500, handled=False, stack=stack)
    detail: str | None = str(exc)

    return JSONResponse(
        status_code=500,
        content={
            "error": "Internal Server Error",
            "detail": detail or "An unexpected error occurred.",
            "request_id": rid,
        },
        headers={"X-Request-ID": rid},
    )


async def database_busy_handler(
    request: Request | WebSocket, exc: Exception,
) -> JSONResponse | None:
    """Do not acquire another DB connection to persist an overload error."""
    rid = getattr(request.state, "request_id", request_id_var.get(""))
    kind = DatabaseFailureKind.from_exception(exc) or DatabaseFailureKind.BUSY
    logger.warning("%s request_id=%s exception_type=%s", kind.value, rid, type(exc).__name__)
    if isinstance(request, WebSocket):
        await close_for_backpressure(request, code=kind.value, message="Database is busy. Retry later.")
        return None
    return JSONResponse(
        status_code=503,
        content={
            "error": "Service temporarily busy",
            "detail": {"code": kind.value, "message": "Database is temporarily unavailable. Please retry later."},
            "request_id": rid,
        },
        headers={"Retry-After": "2", "X-Request-ID": rid},
    )


async def database_error_handler(request: Request | WebSocket, exc: Exception):
    if DatabaseFailureKind.from_exception(exc) is not None:
        return await database_busy_handler(request, exc)
    if isinstance(request, WebSocket):
        await request.close(code=1011, reason="Database operation failed.")
        return None
    return await generic_error_handler(request, exc)


async def _record_server_error(
    request: Request,
    exc: Exception,
    request_id: str,
    *,
    status_code: int,
    handled: bool,
    stack: str | None = None,
) -> None:
    """Persist FastAPI 5xx exceptions into the admin error center.

    Best-effort by design: error capture must never make the original
    exception path worse. It uses a fresh DB session because the route's
    session may already be rolling back.
    """
    try:
        from packages.core.database import async_session
        from packages.core.models.client_error import ClientErrorEvent

        claims = getattr(request.state, "auth_claims", {}) or {}
        message = _clip(_scrub_text(str(exc) or exc.__class__.__name__), 4000) or exc.__class__.__name__
        stack_text = _clip(_scrub_text(stack or "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))), 12000)
        route = _clip(_scrub_text(request.url.path), 500)
        method = request.method.upper()
        fingerprint = _fingerprint_server(method, request.url.path, exc, stack_text)
        async with async_session() as db:
            db.add(ClientErrorEvent(
                entity_id=_clip(_scrub_text(claims.get("entity_id")), 26),
                user_id=_clip(_scrub_text(claims.get("sub")), 26),
                source="api",
                level="error",
                handled=handled,
                name=exc.__class__.__name__,
                message=message,
                stack=stack_text,
                component_stack=None,
                fingerprint=fingerprint,
                route=route,
                url=_clip(_scrub_text(_safe_url(str(request.url))), 2000),
                release=os.getenv("BUILD_VERSION") or os.getenv("APP_VERSION"),
                environment=os.getenv("DEPLOYMENT_MODE", "oss"),
                request_id=_clip(_scrub_text(request_id), 80),
                tags={
                    "method": method,
                    "status": status_code,
                    "mechanism": "fastapi.exception_handler",
                },
                extra={},
                context={},
                ip_address=_clip(_scrub_text(_client_ip(request)), 128),
                user_agent=_clip(_scrub_text(request.headers.get("user-agent")), 1000),
                created_at=datetime.now(timezone.utc),
            ))
            await db.commit()
    except Exception:
        logger.debug("server error capture failed", exc_info=True)


def _safe_url(value: str) -> str:
    try:
        parts = urlsplit(value)
        query = urlencode([(k, "<redacted>") for k, _v in parse_qsl(parts.query, keep_blank_values=True)])
        return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))
    except Exception:
        return value


def _fingerprint_server(method: str, path: str, exc: Exception, stack: str | None) -> str:
    first_frames = "\n".join((stack or "").splitlines()[:8])
    raw = "|".join([
        "api",
        method,
        path,
        exc.__class__.__name__,
        str(exc)[:500],
        first_frames,
    ])
    return hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:32]


def _scrub_text(value) -> str | None:
    if value is None:
        return None
    text = str(value)
    text = _SECRET_RE.sub(lambda m: f"{m.group(1)}=<redacted>", text)
    text = _EMAIL_RE.sub("<email>", text)
    return text.replace("\x00", "")


def _clip(value, max_len: int) -> str | None:
    if value is None:
        return None
    text = str(value)
    if len(text) <= max_len:
        return text
    return text[: max_len - 20] + "...[truncated]"


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

def setup_middleware(app: FastAPI) -> None:
    """Register all middleware on the app (called from main.py).

    Middleware execution order is bottom-to-top (last added runs first),
    so we add in reverse order of desired execution:
      1. RateLimitMiddleware  (added last  -> runs first)
      2. RequestLoggingMiddleware
      3. RequestIDMiddleware  (added first -> runs last / closest to route)
    """
    # Exception handlers (not middleware)
    app.add_exception_handler(HTTPException, http_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(ValidationError, validation_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(SQLAlchemyTimeoutError, database_busy_handler)  # type: ignore[arg-type]
    app.add_exception_handler(DBAPIError, database_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(PostgresError, database_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(Exception, generic_error_handler)  # type: ignore[arg-type]

    # Middleware — added in reverse execution order
    app.add_middleware(RequestIDMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(LocaleMiddleware)
    app.add_middleware(RequestLoggingMiddleware)
    app.add_middleware(RateLimitMiddleware)
    setup_stream_role_guard(app)


def setup_stream_role_guard(app: FastAPI) -> None:
    """Register the stream role guard as the outermost HTTP middleware."""
    app.add_middleware(ChatStreamRoleGuardMiddleware)
