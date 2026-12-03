"""Published static sites.

public_router (unauthenticated):
  *   /api/v1/site-host/{path}   host-routed serving — Caddy's catch-all block
                                 rewrites any unknown-Host request here. A site
                                 serves its published files (GET/HEAD) or passes
                                 every request to its Workspace's server; a
                                 members-only site first asks for sign-in
  GET /api/v1/site-host/__manor/access    the sign-in pass back on the site's host
  GET /api/v1/site-host/__manor/sign-out  ends the visitor's session there
  GET /api/v1/sites/tls-check    Caddy on_demand_tls ``ask`` endpoint — only
                                 hosts registered in the sites table get certs

router (JWT auth, entity-scoped):
  POST   /api/v1/sites/publish        publish/republish a folder or html file
  GET    /api/v1/sites/for-path       publishability + site for a workspace path
  POST   /api/v1/sites/{id}/status    take online/offline
  POST   /api/v1/sites/{id}/pass      a one-time sign-in pass to a members-only site
  POST   /api/v1/sites/{id}/domain    bind a custom domain (status: pending)
  POST   /api/v1/sites/{id}/domain/check  verify DNS points at us → active
  DELETE /api/v1/sites/{id}/domain    unbind
"""
from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.deps import get_current_user
from apps.api.middleware.rate_limit import RateLimiter
from apps.api.web_base import public_web_base
from packages.core.config import get_settings
from packages.core.database import get_db
from packages.core.models import Site, SiteEvent
from packages.core.models.channel import ChannelConfig
from packages.core.models.document import Channel, Document
from packages.core.models.user import User
from packages.core.models.workflow import WorkflowBinding
from packages.core.models.workspace import Workspace
from packages.core.services import site_connections
from packages.core.services import site_publisher as sp
from packages.core.services import site_visitors as sv
from packages.core.permissions import effective_user_role_name, user_is_effective_entity_admin
from packages.core.services.document_access import user_can_edit_document
from packages.core.services.site_access import (
    SitePublishAccessDenied,
    require_site_publish_access,
    resolve_site_publish_target,
    target_entry_path,
    user_can_manage_site,
)
from packages.core.services.workspace_access import (
    user_can_manage_workspace,
)

public_router = APIRouter(tags=["sites-public"])
router = APIRouter(prefix="/api/v1/sites", tags=["sites"])

_DOMAIN_RE = re.compile(r"^(?=.{4,255}$)([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$")
_ACTION_RE = re.compile(r"^[a-z][a-z0-9_.:-]{0,63}$")
_PUBLIC_EVENT_TYPES = {"page_view", "interaction", "form_submit", "chat_open"}
_FORM_ACTIONS = {"subscription", "lead"}
_SENSITIVE_FIELD_PARTS = (
    "password", "passwd", "secret", "token", "api_key", "apikey",
    "card", "cvc", "cvv", "authorization", "cookie",
)
_PRIVATE_URL_FIELD_PARTS = _SENSITIVE_FIELD_PARTS + (
    "email", "phone", "name", "address", "user",
)

# Published sites run on tenant-isolated hosts and may contain generated inline
# CSS/JS plus the cross-origin Manor Webchat embed. The API-wide CSP is
# intentionally ``default-src 'none'`` and would otherwise make every
# published website inert, so site documents opt into this website policy.
# ``frame-ancestors`` is filled per deployment: only the Manor app may frame a
# site (the chat's live preview); any other page is refused.
_SITE_CONTENT_SECURITY_POLICY = (
    "default-src 'self' data: blob: http: https:; "
    "base-uri 'self'; object-src 'none'; frame-ancestors {frame_ancestors}; "
    "form-action 'self' http: https:; "
    "script-src 'self' 'unsafe-inline' http: https:; "
    "style-src 'self' 'unsafe-inline' http: https:; "
    "img-src 'self' data: blob: http: https:; "
    "font-src 'self' data: http: https:; "
    "media-src 'self' data: blob: http: https:; "
    "frame-src 'self' blob: http: https:; "
    "connect-src 'self' http: https: ws: wss:"
)
_site_event_limiter = RateLimiter()
_site_request_limiter = RateLimiter()


def _manor_app_origins() -> list[str]:
    """Origins of the Manor app (APP_URL, PUBLIC_BASE_URL) that may frame a site."""
    settings = get_settings()
    origins: list[str] = []
    for raw in (settings.APP_URL, settings.PUBLIC_BASE_URL):
        try:
            parts = urlsplit(str(raw or "").strip())
        except ValueError:
            continue
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            continue
        origin = f"{parts.scheme}://{parts.netloc.rsplit('@', 1)[-1].lower()}"
        if origin not in origins:
            origins.append(origin)
    return origins


def _site_content_security_policy() -> str:
    return _SITE_CONTENT_SECURITY_POLICY.format(
        frame_ancestors=" ".join(_manor_app_origins()) or "'none'",
    )
logger = logging.getLogger(__name__)


def _sites_domain() -> str:
    return sp.sites_domain()


# Without a sites domain there is no address to serve a site at: slug hosts
# cannot resolve, published URLs come out empty, and the CNAME instructions
# have no target. Publishing in that state would report success and produce
# nothing reachable, so it is refused outright.
HOSTING_NOT_CONFIGURED = (
    "Site hosting is not configured on this deployment: set MANOR_SITES_DOMAIN "
    "(e.g. sites.example.com) and point its DNS at this server."
)


def _require_hosting_configured() -> str:
    domain = _sites_domain()
    if not domain:
        raise HTTPException(status_code=503, detail=HOSTING_NOT_CONFIGURED)
    return domain


def _request_host(request: Request) -> str:
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    return host.split(":")[0].strip().lower().rstrip(".")


def _manor_app_hosts() -> set[str]:
    """Hostnames the Manor app itself is served on.

    A site carries its author's scripts, so it is never served on, or bound to,
    a host where the app keeps a signed-in user's session.
    """
    return {urlsplit(origin).hostname or "" for origin in _manor_app_origins()} - {""}


async def _site_for_host(db: AsyncSession, host: str) -> Site | None:
    if not host or host in _manor_app_hosts():
        return None
    domain = _sites_domain()
    if domain and host.endswith("." + domain):
        label = host[: -(len(domain) + 1)]
        if "." in label or not label:
            return None
        return await db.scalar(select(Site).where(Site.slug == label))
    return await db.scalar(select(Site).where(Site.custom_domain == host))


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for") or ""
    if forwarded:
        return forwarded.split(",", 1)[0].strip() or "unknown"
    return request.client.host if request.client else "unknown"


def _safe_public_properties(values: dict[str, Any]) -> dict[str, Any]:
    """Keep public event payloads small, flat, and free of obvious secrets."""
    clean: dict[str, Any] = {}
    for raw_key, value in list(values.items())[:64]:
        key = str(raw_key).strip()[:100]
        lowered = key.lower().replace("-", "_")
        if not key or any(part in lowered for part in _SENSITIVE_FIELD_PARTS):
            continue
        if isinstance(value, str):
            clean[key] = value[:2000]
        elif isinstance(value, (bool, int, float)) or value is None:
            clean[key] = value
        elif isinstance(value, list):
            clean[key] = [
                item[:500] if isinstance(item, str) else item
                for item in value[:20]
                if isinstance(item, (str, bool, int, float)) or item is None
            ]
    return clean


def _safe_event_location(value: str | None, limit: int) -> str | None:
    """Strip fragments and private query values before analytics storage."""
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
        query = urlencode([
            (key[:100], val[:500])
            for key, val in parse_qsl(parts.query, keep_blank_values=True)[:32]
            if not any(
                private in key.lower().replace("-", "_")
                for private in _PRIVATE_URL_FIELD_PARTS
            )
        ])
        safe = urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))
    except ValueError:
        safe = raw.split("#", 1)[0].split("?", 1)[0]
    return safe[:limit] or None


def _runtime_app_base(request: Request) -> str:
    """Resolve the Manor app origin, never the customer's custom domain."""
    settings = get_settings()
    return (
        (settings.APP_URL or "").strip().rstrip("/")
        or (settings.PUBLIC_BASE_URL or "").strip().rstrip("/")
        or public_web_base(request)
    )


def _site_runtime_script(site: Site, request: Request) -> str:
    connections = dict(site.connections or {})
    channel_token = ""
    # Set by ``site_runtime`` after the selected ChannelConfig is validated.
    runtime_token = getattr(request.state, "site_webchat_token", "")
    if isinstance(runtime_token, str):
        channel_token = runtime_token
    chat_script = (
        f"{_runtime_app_base(request)}/api/v1/public/chat/{channel_token}/embed.js"
        if channel_token else ""
    )
    config = {
        "analytics": bool(connections.get("analytics_enabled", True)),
        "eventsUrl": "/__manor/events",
        "chatScript": chat_script,
    }
    config_json = json.dumps(config, separators=(",", ":")).replace("<", "\\u003c")
    return r'''(function () {
  "use strict";
  if (window.__manorSiteBridge) return;
  window.__manorSiteBridge = true;
  var config = __MANOR_CONFIG__;
  var bridgeScript = document.currentScript;
  var pageStatus = (bridgeScript && bridgeScript.getAttribute("data-manor-status")) || "200";
  var sensitive = /(password|passwd|secret|token|api[_-]?key|card|cvc|cvv|authorization|cookie)/i;

  function sessionId() {
    var key = "manor.site.session";
    try {
      var existing = sessionStorage.getItem(key);
      if (existing) return existing;
      var value = window.crypto && crypto.randomUUID
        ? crypto.randomUUID()
        : String(Date.now()) + "-" + Math.random().toString(36).slice(2);
      sessionStorage.setItem(key, value);
      return value;
    } catch (_) {
      return "session-" + Math.random().toString(36).slice(2);
    }
  }

  function emit(type, action, properties) {
    return fetch(config.eventsUrl, {
      method: "POST",
      credentials: "omit",
      keepalive: true,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        event_type: type,
        action: action || null,
        session_id: sessionId(),
        path: location.pathname + location.search,
        referrer: document.referrer || null,
        properties: properties || {}
      })
    });
  }

  window.manorSite = {
    track: function (name, properties) {
      return emit("interaction", String(name || "interaction"), properties || {});
    }
  };

  if (config.analytics) {
    emit("page_view", null, {
      status: pageStatus,
      title: document.title,
      language: navigator.language || "",
      screen: String(screen.width || 0) + "x" + String(screen.height || 0),
      utm_source: new URLSearchParams(location.search).get("utm_source") || "",
      utm_medium: new URLSearchParams(location.search).get("utm_medium") || "",
      utm_campaign: new URLSearchParams(location.search).get("utm_campaign") || ""
    }).catch(function () {});
  }

  document.addEventListener("click", function (event) {
    var target = event.target && event.target.closest
      ? event.target.closest("[data-manor-event]") : null;
    if (!target || !config.analytics) return;
    emit("interaction", target.getAttribute("data-manor-event"), {
      label: (target.getAttribute("aria-label") || target.textContent || "").trim().slice(0, 160)
    }).catch(function () {});
  });

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    var action = form.getAttribute("data-manor-action");
    if (action !== "subscription" && action !== "lead") return;
    event.preventDefault();
    if (form.getAttribute("aria-busy") === "true") return;
    form.setAttribute("aria-busy", "true");
    var values = {};
    new FormData(form).forEach(function (value, key) {
      if (sensitive.test(key) || (typeof File !== "undefined" && value instanceof File)) return;
      var safeValue = String(value).slice(0, 2000);
      if (Object.prototype.hasOwnProperty.call(values, key)) {
        values[key] = Array.isArray(values[key]) ? values[key].concat([safeValue]) : [values[key], safeValue];
      } else {
        values[key] = safeValue;
      }
    });
    var status = form.querySelector("[data-manor-status]");
    if (status) status.textContent = form.getAttribute("data-manor-pending") || "Sending…";
    emit("form_submit", action, values).then(function (response) {
      if (!response.ok) throw new Error("submit_failed");
      if (status) status.textContent = form.getAttribute("data-manor-success") || "Thanks — we received it.";
      if (form.getAttribute("data-manor-reset") !== "false") form.reset();
      form.dispatchEvent(new CustomEvent("manor:submit-success", { bubbles: true, detail: { action: action } }));
    }).catch(function () {
      if (status) status.textContent = form.getAttribute("data-manor-error") || "Couldn't send. Please try again.";
      form.dispatchEvent(new CustomEvent("manor:submit-error", { bubbles: true, detail: { action: action } }));
    }).finally(function () {
      form.removeAttribute("aria-busy");
    });
  });

  window.addEventListener("manor:webchat-open", function () {
    if (config.analytics) emit("chat_open", "customer_service", {}).catch(function () {});
  });

  if (config.chatScript) {
    var script = document.createElement("script");
    script.async = true;
    script.src = config.chatScript;
    script.dataset.label = "Open customer service";
    document.head.appendChild(script);
  }
})();'''.replace("__MANOR_CONFIG__", config_json)


class SiteEventBody(BaseModel):
    event_type: str
    action: str | None = None
    session_id: str | None = None
    path: str | None = None
    referrer: str | None = None
    properties: dict[str, Any] = Field(default_factory=dict)


async def _active_site_from_request(request: Request, db: AsyncSession) -> Site:
    site = await _site_for_host(db, _request_host(request))
    if not _serving(site):
        raise HTTPException(status_code=404, detail="Site not found")
    return site


def _serving(site: Site | None) -> bool:
    """Online, and with something to serve: a published snapshot, or a Workspace server."""
    if site is None or site.status != "active":
        return False
    if site.target == "workspace_server":
        return bool(site.workspace_id)
    return site.revision >= 1


@public_router.get("/api/v1/site-host/__manor/runtime.js")
async def site_runtime(request: Request, db: AsyncSession = Depends(get_db)):
    site = await _active_site_from_request(request, db)
    connections = dict(site.connections or {})
    channel_id = connections.get("customer_service_channel_config_id")
    if channel_id and site.workspace_id:
        channel = await db.scalar(
            select(ChannelConfig).where(
                ChannelConfig.id == str(channel_id),
                ChannelConfig.entity_id == site.entity_id,
                ChannelConfig.channel_type == "webchat",
                ChannelConfig.status == "active",
            )
        )
        binding_exists = await db.scalar(
            select(Channel.id).where(
                Channel.entity_id == site.entity_id,
                Channel.workspace_id == site.workspace_id,
                Channel.type == "webchat",
                Channel.status == "active",
                Channel.config["channel_config_id"].astext == str(channel_id),
            )
        )
        token = (channel.config or {}).get("public_token") if channel else None
        if binding_exists and isinstance(token, str) and token:
            request.state.site_webchat_token = token
    return Response(
        content=_site_runtime_script(site, request),
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
    )


@public_router.post("/api/v1/site-host/__manor/events", status_code=202)
async def record_site_event(
    body: SiteEventBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    site = await _active_site_from_request(request, db)
    event_type = body.event_type.strip().lower()
    action = body.action.strip().lower() if body.action else None
    if event_type not in _PUBLIC_EVENT_TYPES:
        raise HTTPException(status_code=422, detail="unsupported event type")
    if action and not _ACTION_RE.match(action):
        raise HTTPException(status_code=422, detail="invalid event action")
    if event_type == "form_submit" and action not in _FORM_ACTIONS:
        raise HTTPException(status_code=422, detail="unsupported form action")
    if len(json.dumps(body.properties, default=str)) > 16_384:
        raise HTTPException(status_code=413, detail="event payload is too large")

    ip = _client_ip(request)
    limit = _site_event_limiter.check_sync(
        f"site-event:{site.id}:{ip}", 120, 60,
    )
    if not limit.allowed:
        raise HTTPException(
            status_code=429,
            detail="too many site events",
            headers={"Retry-After": str(limit.retry_after or 60)},
        )
    if event_type == "form_submit":
        form_limit = _site_event_limiter.check_sync(
            f"site-form:{site.id}:{ip}", 10, 3600,
        )
        if not form_limit.allowed:
            raise HTTPException(
                status_code=429,
                detail="too many form submissions",
                headers={"Retry-After": str(form_limit.retry_after or 3600)},
            )

    connections = dict(site.connections or {})
    analytics_enabled = bool(connections.get("analytics_enabled", True))
    if event_type != "form_submit" and not analytics_enabled:
        return {"accepted": True, "tracked": False}

    properties = _safe_public_properties(body.properties)
    safe_path = _safe_event_location(body.path, 1024)
    safe_referrer = _safe_event_location(body.referrer, 2048)
    run = None
    if event_type == "form_submit":
        binding_id = connections.get(f"{action}_workflow_binding_id")
        if not binding_id or not site.workspace_id:
            raise HTTPException(status_code=409, detail="form is not connected")
        binding = await db.scalar(
            select(WorkflowBinding).where(
                WorkflowBinding.id == str(binding_id),
                WorkflowBinding.entity_id == site.entity_id,
                WorkflowBinding.workspace_id == site.workspace_id,
                WorkflowBinding.enabled.is_(True),
                WorkflowBinding.status == "active",
            )
        )
        if binding is None:
            raise HTTPException(status_code=409, detail="form connection is unavailable")
        from packages.core.services.workflow_service import start_workflow_from_binding

        trigger_data = {
            **properties,
            "site_id": site.id,
            "site_name": site.name,
            "site_url": sp.site_public_url(site),
            "site_path": safe_path or "",
            "site_action": action,
        }
        try:
            run = await start_workflow_from_binding(
                db,
                binding,
                trigger_data=trigger_data,
                trigger_source="site_form",
                execution_workspace_id=site.workspace_id,
            )
        except ValueError as exc:
            logger.warning("Site %s form connection failed: %s", site.id, exc)
            await db.rollback()
            raise HTTPException(status_code=409, detail="form connection is unavailable")

    event = SiteEvent(
        site_id=site.id,
        entity_id=site.entity_id,
        workspace_id=site.workspace_id,
        event_type=event_type,
        action=action,
        session_id=(body.session_id or "")[:64] or None,
        path=safe_path,
        referrer=safe_referrer,
        properties=properties,
    )
    db.add(event)
    await db.commit()
    queued = False
    if run is not None:
        from packages.core.ai.workflow_runner import WorkflowRunner

        queued = WorkflowRunner.enqueue(run.id)
    return {
        "accepted": True,
        "tracked": True,
        "workflow_started": run is not None,
        "workflow_queued": queued if run is not None else None,
    }


# ── Members-only sites: sign-in through the app, a session on the site's host ──


def _request_is_https(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "").split(",")[0].strip().lower()
    return proto == "https"


def _site_origin_for_host(site: Site, host: str) -> str | None:
    """The origin a visitor used for this site, when ``host`` is one of its own addresses."""
    host = (host or "").strip().lower().rstrip(".")
    if site.custom_domain and host == site.custom_domain:
        return f"https://{host}"
    platform = sp.site_platform_url(site)
    if platform and urlsplit(platform).hostname == host:
        return platform
    return None


def _sign_in_url(request: Request, site: Site, path: str) -> str:
    query = urlencode({"site": site.id, "host": _request_host(request), "next": sv.safe_next(path)})
    return f"{_runtime_app_base(request)}/site-access?{query}"


def _ask_to_sign_in(request: Request, site: Site, path: str) -> Response:
    """A browser goes to the app to sign in; anything else is told to."""
    url = _sign_in_url(request, site, path)
    if request.method == "GET" and "text/html" in (request.headers.get("accept") or ""):
        return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})
    return Response(
        content=json.dumps({"code": "sign_in_required", "message": "Sign in to open this site.", "sign_in": url}),
        status_code=401, media_type="application/json", headers={"Cache-Control": "no-store"},
    )


async def _site_visitor(request: Request, db: AsyncSession, site: Site) -> dict[str, str] | None:
    held = sv.read_session(request.cookies.get(sv.SESSION_COOKIE), site_id=site.id)
    if held is None:
        return None
    return await sv.member_identity(db, site=site, user_id=held[0], token_version=held[1])


@public_router.get("/api/v1/site-host/__manor/access")
async def site_access_return(
    request: Request, code: str = Query(""), next: str = Query("/"), db: AsyncSession = Depends(get_db),
):
    """Take a one-time sign-in pass made by the app and start the visitor's session on this host."""
    site = await _active_site_from_request(request, db)
    held = await sv.take_pass(code, site_id=site.id)
    if held is None:
        return PlainTextResponse("This sign-in link has expired or was already used. Open the site again to sign in.",
                                 status_code=400, headers={"Cache-Control": "no-store"})
    response = RedirectResponse(sv.safe_next(next), status_code=303, headers={"Cache-Control": "no-store"})
    response.set_cookie(
        sv.SESSION_COOKIE, sv.sign_session(site_id=site.id, user_id=held[0], token_version=held[1]),
        max_age=sv.SESSION_SECONDS, httponly=True, secure=_request_is_https(request), samesite="lax", path="/",
    )
    return response


@public_router.get("/api/v1/site-host/__manor/sign-out")
async def site_sign_out(request: Request, db: AsyncSession = Depends(get_db)):
    await _active_site_from_request(request, db)
    response = RedirectResponse("/", status_code=303, headers={"Cache-Control": "no-store"})
    response.delete_cookie(sv.SESSION_COOKIE, path="/")
    return response


# ── Sites that serve a Workspace's server ──

_MAX_SERVER_REQUEST_BYTES = 10 * 1024 * 1024
# Not passed on: hop-by-hop headers, and what the platform sets itself.
_HOP_HEADERS = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection", "te", "trailer",
    "trailers", "transfer-encoding", "upgrade", "host", "content-length", "forwarded", "x-forwarded-for",
    "x-forwarded-host", "x-forwarded-proto", "x-real-ip",
})
_SITE_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


def _without_session_cookie(value: str) -> str:
    kept = [part for part in value.split(";") if part.strip().split("=", 1)[0] != sv.SESSION_COOKIE]
    return ";".join(kept).strip()


def _inbound_headers(request: Request, site: Site, visitor: dict[str, str] | None) -> dict[str, str]:
    """What the server is told: the visitor's headers, minus the platform's; who it is when signed in.

    ``X-Manor-*`` headers come only from Manor: a visitor cannot send them.
    """
    headers: dict[str, str] = {}
    for name, value in request.headers.items():
        lower = name.lower()
        if lower in _HOP_HEADERS or lower.startswith("x-manor-") or lower.startswith("cf-"):
            continue
        if lower == "cookie":
            value = _without_session_cookie(value)
            if not value:
                continue
        headers[lower] = value
    headers["x-forwarded-for"] = _client_ip(request)
    headers["x-forwarded-host"] = _request_host(request)
    headers["x-forwarded-proto"] = "https" if _request_is_https(request) else "http"
    headers["x-manor-access"] = site.access
    # Which company's address this is: a server its author runs for everyone keeps each company's data apart by it.
    headers["x-manor-company"] = site.entity_id
    if site.workspace_id:
        headers["x-manor-workspace"] = str(site.workspace_id)
    if visitor:
        headers["x-manor-user-id"] = visitor["id"]
        headers["x-manor-user-email"] = visitor["email"]
    return headers


def _outbound_headers(answer) -> list[tuple[bytes, bytes]]:
    """The server's answer headers, minus hop-by-hop ones and any attempt to set the visitor's session.

    A server that sends no Content-Security-Policy gets the website policy that
    published sites use; without it the API's ``default-src 'none'`` baseline
    would block every script, style and request the server's pages make.
    """
    kept: list[tuple[bytes, bytes]] = []
    decoded = answer.is_stream_consumed
    has_policy = False
    for name, value in answer.headers.multi_items():
        lower = name.lower()
        if lower in _HOP_HEADERS or lower in {"date", "server"} or (decoded and lower == "content-encoding"):
            continue
        if lower == "set-cookie" and value.strip().split("=", 1)[0] == sv.SESSION_COOKIE:
            continue
        has_policy = has_policy or lower == "content-security-policy"
        kept.append((lower.encode("latin-1"), value.encode("latin-1", errors="replace")))
    if not has_policy:
        kept.append((b"content-security-policy", _site_content_security_policy().encode("latin-1")))
    return kept


def _raw_target(request: Request, path: str) -> str:
    """The path and query as the visitor sent them (still percent-encoded)."""
    raw = request.scope.get("raw_path")
    prefix = b"/api/v1/site-host"
    if isinstance(raw, bytes) and raw.startswith(prefix):
        target = raw[len(prefix):].decode("latin-1") or "/"
    else:
        target = "/" + (path or "").lstrip("/")
    if not target.startswith("/"):
        target = "/" + target
    query = request.url.query
    return target + (f"?{query}" if query else "")


def _server_unavailable(error) -> Response:
    # The reason is the owner's to read (the server page, its log); visitors get a plain line.
    logger.warning("[site] server of site could not answer: %s %s", error.code, error.message[:200])
    status = {"no_server": 503, "no_runner": 503, "credits_exhausted": 503,
              "credit_check_unavailable": 503, "not_hosted": 503}.get(error.code, 502)
    messages = {
        "no_server": "This app has not been released yet.",
        "no_runner": "This app cannot start right now. Try again in a moment.",
        "credits_exhausted": "This app is paused for now. Try again later.",
        "not_hosted": "This app is no longer available.",
        "credit_check_unavailable": "This app cannot start right now. Try again in a moment.",
    }
    return PlainTextResponse(messages.get(error.code, "This app could not be reached. Try again in a moment."),
                             status_code=status, headers={"Cache-Control": "no-store", "Retry-After": "5"})


async def _pass_to_server(request: Request, db: AsyncSession, site: Site, path: str,
                          visitor: dict[str, str] | None) -> Response:
    """Pass the request to the Workspace's server (waking it when it sleeps) and stream its answer back."""
    from packages.core.database import async_session
    from packages.core.services import workspace_server_runner as server

    limit = int(get_settings().SITE_SERVER_REQUESTS_PER_MINUTE or 0)
    if limit > 0:
        verdict = await _site_request_limiter.check(f"site-request:{site.id}:{_client_ip(request)}", limit, 60)
        if not verdict.allowed:
            return PlainTextResponse("Too many requests. Slow down and try again shortly.", status_code=429,
                                     headers={"Retry-After": str(verdict.retry_after or 60)})
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MAX_SERVER_REQUEST_BYTES:
            return PlainTextResponse("The request is larger than 10 MB.", status_code=413)
    try:
        # Its own Workspace's server, or the author's it was installed from (run by the author for everyone).
        entity_id, workspace_id = await server.entry_target(db, site)
    except server.ServerError as error:
        return _server_unavailable(error)
    headers = _inbound_headers(request, site, visitor)
    target = _raw_target(request, path)
    # The answer can take as long as the server needs: hold no transaction meanwhile.
    await db.commit()
    opened = server.open_request(async_session, entity_id=entity_id, workspace_id=workspace_id,
                                 method=request.method, path=target, headers=headers, body=body)
    try:
        answer = await opened.__aenter__()
    except server.ServerError as error:
        return _server_unavailable(error)
    closed = False

    async def close() -> None:
        nonlocal closed
        if not closed:
            closed = True
            await opened.__aexit__(None, None, None)

    async def chunks():
        try:
            if answer.is_stream_consumed:
                yield answer.content
            else:
                async for piece in answer.aiter_raw():
                    yield piece
        finally:
            await close()

    from starlette.background import BackgroundTask

    response = StreamingResponse(chunks(), status_code=answer.status_code, background=BackgroundTask(close))
    response.raw_headers = _outbound_headers(answer)
    return response


@public_router.api_route("/api/v1/site-host/{path:path}", methods=_SITE_METHODS)
async def serve_site(path: str, request: Request, db: AsyncSession = Depends(get_db)):
    site = await _site_for_host(db, _request_host(request))
    if not _serving(site):
        raise HTTPException(status_code=404, detail="Site not found")
    rel = (path or "").strip("/")
    if rel == "__manor" or rel.startswith("__manor/"):
        raise HTTPException(status_code=404, detail="Not found")
    visitor = None
    if site.access == "members":
        visitor = await _site_visitor(request, db, site)
        if visitor is None:
            return _ask_to_sign_in(request, site, _raw_target(request, path))
    if site.target == "workspace_server":
        return await _pass_to_server(request, db, site, path, visitor)
    if request.method not in ("GET", "HEAD"):
        raise HTTPException(status_code=405, detail="Method not allowed", headers={"Allow": "GET, HEAD"})
    root = os.path.realpath(sp.site_serving_root(site.entity_id, site))
    full = None
    for candidate in sp.site_path_candidates(rel):
        candidate_path = os.path.realpath(os.path.join(root, candidate))
        if candidate_path.startswith(root + os.sep) and os.path.isfile(candidate_path):
            full = candidate_path
            break
    if full is not None and rel:
        # Relative links resolve against the URL, so serve every page at its
        # canonical address: folder pages end with "/", clean URLs do not.
        trailing = (path or "").endswith("/")
        canonical = None
        if candidate == f"{rel}/index.html" and not trailing:
            canonical = f"/{rel}/"
        elif candidate == f"{rel}.html" and trailing:
            canonical = f"/{rel}"
        if canonical:
            query = request.url.query
            return RedirectResponse(canonical + (f"?{query}" if query else ""), status_code=308)
    status_code = 200
    if full is None:
        custom_404 = os.path.join(root, "404.html")
        missing_page = not os.path.splitext(rel)[1] or rel.lower().endswith((".html", ".htm"))
        if not missing_page:
            # Real missing assets 404.
            raise HTTPException(status_code=404, detail="Not found")
        if os.path.isfile(custom_404):
            # A site that ships 404.html is multi-page: unknown paths are misses.
            full, status_code = custom_404, 404
        elif os.path.splitext(rel)[1]:
            raise HTTPException(status_code=404, detail="Not found")
        else:
            # Extension-less path → SPA fallback to the entry.
            full = os.path.join(root, site.entry)
            if not os.path.isfile(full):
                raise HTTPException(status_code=404, detail="Not found")
    ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
    is_html = ctype.startswith("text/html")
    # A members-only site's files are never kept by shared caches.
    shared = "private" if site.access == "members" else "public"
    headers = {
        "Cache-Control": "no-cache" if is_html else f"{shared}, max-age=3600",
        "X-Content-Type-Options": "nosniff",
    }
    if is_html:
        headers["Content-Security-Policy"] = _site_content_security_policy()
        headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        with open(full, "rb") as html_file:
            html = html_file.read().decode("utf-8", errors="replace")
        marker = '<script defer src="/__manor/runtime.js"></script>'
        # The 404 page tells the bridge so its view is not counted as a page view.
        tag = (
            '<script defer src="/__manor/runtime.js" data-manor-status="404"></script>'
            if status_code == 404 else marker
        )
        if marker in html:
            html = html.replace(marker, tag, 1)
        else:
            body_close = html.lower().rfind("</body>")
            html = (
                html[:body_close] + tag + html[body_close:]
                if body_close >= 0 else html + tag
            )
        return HTMLResponse(content=html, headers=headers, status_code=status_code)
    return FileResponse(full, media_type=ctype, headers=headers)


@public_router.get("/api/v1/sites/tls-check")
async def tls_check(domain: str = Query(...), db: AsyncSession = Depends(get_db)):
    host = domain.strip().lower().rstrip(".")
    base = _sites_domain()
    if base and host == base:
        return Response(status_code=200)
    site = await _site_for_host(db, host)
    if site is not None and site.status == "active":
        return Response(status_code=200)
    raise HTTPException(status_code=404, detail="unknown domain")


# ── Management (auth) ────────────────────────────────────────────────────────


def _site_payload(site: Site) -> dict:
    domain = _sites_domain()
    connections = dict(site.connections or {})
    return {
        "id": site.id,
        "name": site.name,
        "slug": site.slug,
        "status": site.status,
        "revision": site.revision,
        "url": sp.site_public_url(site),
        "platform_url": sp.site_platform_url(site),
        "sites_domain": domain,
        "custom_domain": site.custom_domain,
        "domain_status": site.domain_status,
        "published_at": site.published_at.isoformat() if site.published_at else None,
        "source_path": site.source_path,
        "target": site.target,
        "access": site.access,
        "workspace_id": site.workspace_id,
        "connections": {
            "customer_service_channel_config_id": connections.get(
                "customer_service_channel_config_id"
            ),
            "subscription_workflow_binding_id": connections.get(
                "subscription_workflow_binding_id"
            ),
            "lead_workflow_binding_id": connections.get(
                "lead_workflow_binding_id"
            ),
            "analytics_enabled": bool(connections.get("analytics_enabled", True)),
        },
    }


async def _owned_site(db: AsyncSession, site_id: str, user: User) -> Site:
    site = await db.scalar(
        select(Site).where(Site.id == site_id, Site.entity_id == user.entity_id)
    )
    if site is None:
        raise HTTPException(status_code=404, detail="site not found")
    if await user_can_manage_site(db, user=user, site=site):
        return site
    raise HTTPException(status_code=403, detail="Site management access is required")


def _target_entry_path(target: sp.PublishTarget) -> str:
    return target_entry_path(target)


async def _documents_for_paths(
    db: AsyncSession,
    *,
    entity_id: str,
    paths: set[str],
) -> list[Document]:
    if not paths:
        return []
    return list((await db.scalars(
        select(Document).where(
            Document.entity_id == entity_id,
            Document.fs_path.in_(sorted(paths)),
            Document.is_trashed.is_(False),
        )
    )).all())


async def _can_edit_document(
    db: AsyncSession,
    *,
    document: Document,
    user: User,
) -> bool:
    return await user_can_edit_document(db, document, user=user)


async def _can_edit_all_documents(
    db: AsyncSession,
    *,
    documents: list[Document],
    user: User,
) -> bool:
    if not documents:
        return False
    for document in documents:
        if not await _can_edit_document(db, document=document, user=user):
            return False
    return True


async def _can_edit_target_entry(
    db: AsyncSession,
    *,
    user: User,
    target: sp.PublishTarget,
) -> bool:
    if await user_is_effective_entity_admin(db, user):
        return True
    documents = await _documents_for_paths(
        db,
        entity_id=user.entity_id,
        paths={_target_entry_path(target)},
    )
    return await _can_edit_all_documents(db, documents=documents, user=user)


async def _require_target_publish_access(
    db: AsyncSession,
    *,
    user: User,
    target: sp.PublishTarget,
    included_paths: set[str],
) -> None:
    try:
        await require_site_publish_access(
            db,
            user=user,
            target=target,
            included_paths=included_paths,
        )
    except SitePublishAccessDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


async def _target_workspace(
    db: AsyncSession,
    *,
    entity_id: str,
    target: sp.PublishTarget,
    site: Site | None = None,
) -> Workspace | None:
    """Resolve the Workspace recorded when the generated entry file was saved."""
    documents = await _documents_for_paths(
        db,
        entity_id=entity_id,
        paths={_target_entry_path(target)},
    )
    document = documents[0] if len(documents) == 1 else None
    metadata = dict(document.metadata_ or {}) if document else {}
    origin = metadata.get("origin") if isinstance(metadata.get("origin"), dict) else {}
    workspace_id = str(origin.get("workspace_id") or "").strip()
    if not workspace_id and site is not None:
        workspace_id = str(site.workspace_id or "").strip()
    if not workspace_id:
        return None
    return await db.scalar(
        select(Workspace).where(
            Workspace.id == workspace_id,
            Workspace.entity_id == entity_id,
            Workspace.deleted_at.is_(None),
            Workspace.status.in_(("active", "paused")),
        )
    )


async def _site_connection_plan(
    db: AsyncSession,
    *,
    entity_id: str,
    target: sp.PublishTarget,
    user: User,
    features: sp.SiteBridgeFeatures,
    site: Site | None = None,
) -> dict:
    workspace = await _target_workspace(
        db, entity_id=entity_id, target=target, site=site
    )
    can_auto_connect = bool(
        workspace is not None
        and await user_can_manage_workspace(
            db,
            workspace_id=workspace.id,
            user_id=user.id,
            entity_role=await effective_user_role_name(db, user),
        )
    )
    actions = {
        "customer_service": "not_available",
        "lead_flow": "not_detected",
        "subscription_flow": "not_detected",
        "analytics": "enable",
    }
    if workspace is not None and can_auto_connect:
        actions["customer_service"] = (
            "reuse"
            if await site_connections.workspace_webchat(
                db, entity_id=entity_id, workspace_id=workspace.id
            )
            else "create"
        )
        if features.lead_forms:
            actions["lead_flow"] = (
                "reuse"
                if await site_connections.managed_flow_binding(
                    db,
                    entity_id=entity_id,
                    workspace_id=workspace.id,
                    action="lead",
                )
                else "create"
            )
        if features.subscription_forms:
            actions["subscription_flow"] = (
                "reuse"
                if await site_connections.managed_flow_binding(
                    db,
                    entity_id=entity_id,
                    workspace_id=workspace.id,
                    action="subscription",
                )
                else "create"
            )
    return {
        "eligible": workspace is not None,
        "can_auto_connect": can_auto_connect,
        "workspace_id": workspace.id if can_auto_connect else None,
        "workspace_name": workspace.name if can_auto_connect else None,
        "features": features.as_dict(),
        "actions": actions,
        "reason": (
            None
            if can_auto_connect
            else "workspace_manage_required"
            if workspace
            else "no_workspace_origin"
        ),
    }


class PublishBody(BaseModel):
    path: str
    name: str
    auto_connect: bool = False
    expected_snapshot_hash: str | None = Field(
        default=None,
        pattern=r"^[a-f0-9]{64}$",
    )


@router.post("/publish")
async def publish_site(
    body: PublishBody,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_hosting_configured()
    try:
        target, project = await resolve_site_publish_target(
            db, entity_id=user.entity_id, path=body.path,
        )
    except sp.SitePublishError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if target is None:
        raise HTTPException(
            status_code=422,
            detail=(
                f"{body.path!r} is not publishable: publish a code project, a folder whose "
                "root contains index.html, or a single .html file"
            ),
        )
    project_id = (
        project.id if project is not None and project.root_path == target.root_rel else None
    )
    try:
        prepared = await asyncio.to_thread(
            sp.prepare_publication,
            user.entity_id,
            target,
        )
    except (OSError, sp.SitePublishError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        if (
            body.expected_snapshot_hash is not None
            and prepared.content_hash != body.expected_snapshot_hash
        ):
            raise HTTPException(
                status_code=409,
                detail="The site changed after confirmation; review the updated publish plan",
            )
        await _require_target_publish_access(
            db,
            user=user,
            target=target,
            included_paths=prepared.included_source_paths,
        )
        existing_site = await db.scalar(
            select(Site).where(
                Site.entity_id == user.entity_id,
                Site.source_path == target.root_rel,
            )
        )
        if existing_site is not None:
            await _owned_site(db, existing_site.id, user)
        workspace = await _target_workspace(
            db,
            entity_id=user.entity_id,
            target=target,
            site=existing_site,
        )
        connections = None
        if body.auto_connect and workspace is not None:
            if not await user_can_manage_workspace(
                db,
                workspace_id=workspace.id,
                user_id=user.id,
                entity_role=await effective_user_role_name(db, user),
            ):
                raise HTTPException(
                    status_code=403,
                    detail="Only a Workspace owner can auto-connect a published site",
                )
            features = sp.inspect_prepared_site_bridge(prepared)
            connections = await site_connections.provision_site_connections(
                db, user=user, workspace=workspace, features=features
            )
        result = await sp.publish(
            db,
            entity_id=user.entity_id,
            rel_path=target.root_rel,
            name=body.name,
            created_by_user_id=user.id,
            manage_as_user=user,
            workspace_id=workspace.id if workspace else None,
            connections=connections,
            prepared=prepared,
            project_id=project_id,
        )
        prepared = None
    except SitePublishAccessDenied as e:
        await db.rollback()
        raise HTTPException(status_code=403, detail=str(e)) from e
    except sp.SitePublishError as e:
        await db.rollback()
        raise HTTPException(status_code=422, detail=str(e)) from e
    finally:
        if prepared is not None:
            await asyncio.to_thread(prepared.cleanup)
    return {
        **_site_payload(result.site),
        "excluded": [{"path": f.rel, "sensitive": f.sensitive} for f in result.excluded],
        "auto_connected": connections is not None,
    }


@router.get("/for-path")
async def site_for_path(
    path: str = Query(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        target, _project = await resolve_site_publish_target(
            db, entity_id=user.entity_id, path=path,
        )
    except sp.SitePublishError:
        target = None
    site = None
    if target is not None:
        site = await db.scalar(
            select(Site).where(
                Site.entity_id == user.entity_id, Site.source_path == target.root_rel
            )
        )
    can_edit_target = bool(
        target is not None
        and await _can_edit_target_entry(db, user=user, target=target)
    )
    can_view_site = can_edit_target
    if site is not None and not can_view_site:
        try:
            await _owned_site(db, site.id, user)
            can_view_site = True
        except HTTPException as exc:
            if exc.status_code not in {403, 404}:
                raise
    if not can_view_site:
        target = None
        site = None
    can_publish_target = False
    auto_connection_plan = None
    publish_snapshot_hash = None
    prepared: sp.PreparedPublication | None = None
    if target is not None and can_edit_target:
        try:
            from packages.core.database_runtime import release_read_transaction

            await release_read_transaction(db)
            prepared = await asyncio.to_thread(
                sp.prepare_publication,
                user.entity_id,
                target,
            )
            await require_site_publish_access(
                db,
                user=user,
                target=target,
                included_paths=prepared.included_source_paths,
            )
            can_publish_target = True
            publish_snapshot_hash = prepared.content_hash
            auto_connection_plan = await _site_connection_plan(
                db,
                entity_id=user.entity_id,
                target=target,
                user=user,
                features=sp.inspect_prepared_site_bridge(prepared),
                site=site,
            )
        except (OSError, sp.SitePublishError, SitePublishAccessDenied):
            auto_connection_plan = None
        finally:
            if prepared is not None:
                await asyncio.to_thread(prepared.cleanup)
    return {
        "publishable": target is not None and can_publish_target,
        "target": target.root_rel if target and can_publish_target else None,
        "site": _site_payload(site) if site else None,
        "hosting_configured": bool(_sites_domain()),
        "auto_connection_plan": auto_connection_plan,
        "publish_snapshot_hash": publish_snapshot_hash,
    }


class StatusBody(BaseModel):
    status: str


class SiteConnectionsBody(BaseModel):
    workspace_id: str | None = None
    customer_service_channel_config_id: str | None = None
    subscription_workflow_binding_id: str | None = None
    lead_workflow_binding_id: str | None = None
    analytics_enabled: bool = True


def _connections_payload(site: Site) -> dict:
    payload = _site_payload(site)
    return {
        "site_id": site.id,
        "workspace_id": site.workspace_id,
        **payload["connections"],
    }


@router.get("/{site_id}/connections")
async def get_site_connections(
    site_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    site = await _owned_site(db, site_id, user)
    return _connections_payload(site)


async def _validate_site_binding(
    db: AsyncSession,
    *,
    binding_id: str | None,
    entity_id: str,
    workspace_id: str,
    label: str,
) -> None:
    if not binding_id:
        return
    binding = await db.scalar(
        select(WorkflowBinding).where(
            WorkflowBinding.id == binding_id,
            WorkflowBinding.entity_id == entity_id,
            WorkflowBinding.workspace_id == workspace_id,
            WorkflowBinding.enabled.is_(True),
            WorkflowBinding.status == "active",
        )
    )
    if binding is None:
        raise HTTPException(status_code=422, detail=f"invalid {label} Flow connection")


@router.put("/{site_id}/connections")
async def update_site_connections(
    site_id: str,
    body: SiteConnectionsBody,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    site = await _owned_site(db, site_id, user)
    current_workspace_id = str(site.workspace_id or "").strip() or None
    if current_workspace_id and current_workspace_id != body.workspace_id:
        if not await user_can_manage_workspace(
            db,
            workspace_id=current_workspace_id,
            user_id=user.id,
            entity_role=await effective_user_role_name(db, user),
        ):
            raise HTTPException(
                status_code=403,
                detail="Only a Workspace owner can disconnect or move this site",
            )
    selected_ids = (
        body.customer_service_channel_config_id,
        body.subscription_workflow_binding_id,
        body.lead_workflow_binding_id,
    )
    if not body.workspace_id:
        if any(selected_ids):
            raise HTTPException(
                status_code=422,
                detail="select a Workspace before connecting Customer Service or Flows",
            )
    else:
        workspace = await db.scalar(
            select(Workspace).where(
                Workspace.id == body.workspace_id,
                Workspace.entity_id == user.entity_id,
                Workspace.deleted_at.is_(None),
                Workspace.status.in_(("active", "paused")),
            )
        )
        if workspace is None:
            raise HTTPException(status_code=422, detail="invalid Workspace connection")
        if not await user_can_manage_workspace(
            db,
            workspace_id=workspace.id,
            user_id=user.id,
            entity_role=await effective_user_role_name(db, user),
        ):
            raise HTTPException(
                status_code=403,
                detail="Only a Workspace owner can connect a site to this Workspace",
            )

        if body.customer_service_channel_config_id:
            channel = await db.scalar(
                select(ChannelConfig).where(
                    ChannelConfig.id == body.customer_service_channel_config_id,
                    ChannelConfig.entity_id == user.entity_id,
                    ChannelConfig.channel_type == "webchat",
                    ChannelConfig.status == "active",
                )
            )
            channel_binding = await db.scalar(
                select(Channel).where(
                    Channel.entity_id == user.entity_id,
                    Channel.workspace_id == body.workspace_id,
                    Channel.type == "webchat",
                    Channel.status == "active",
                    Channel.config["channel_config_id"].astext
                    == body.customer_service_channel_config_id,
                )
            )
            token = (channel.config or {}).get("public_token") if channel else None
            if channel is None or channel_binding is None or not token:
                raise HTTPException(
                    status_code=422,
                    detail="invalid Customer Service Webchat connection",
                )

        await _validate_site_binding(
            db,
            binding_id=body.subscription_workflow_binding_id,
            entity_id=user.entity_id,
            workspace_id=body.workspace_id,
            label="subscription",
        )
        await _validate_site_binding(
            db,
            binding_id=body.lead_workflow_binding_id,
            entity_id=user.entity_id,
            workspace_id=body.workspace_id,
            label="lead",
        )

    site.workspace_id = body.workspace_id
    site.connections = {
        "customer_service_channel_config_id": body.customer_service_channel_config_id,
        "subscription_workflow_binding_id": body.subscription_workflow_binding_id,
        "lead_workflow_binding_id": body.lead_workflow_binding_id,
        "analytics_enabled": body.analytics_enabled,
    }
    await db.commit()
    return _site_payload(site)


@router.get("/{site_id}/analytics")
async def get_site_analytics(
    site_id: str,
    days: int = Query(default=30, ge=1, le=365),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    site = await _owned_site(db, site_id, user)
    from packages.core.services.site_analytics import site_analytics_summary

    return await site_analytics_summary(db, site, days=days)


@router.post("/{site_id}/status")
async def set_status(
    site_id: str,
    body: StatusBody,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    site = await _owned_site(db, site_id, user)
    if body.status not in ("active", "offline"):
        raise HTTPException(status_code=422, detail="status must be active|offline")
    if body.status == "active" and site.status != "active" and site.target == "files":
        prepared: sp.PreparedPublication | None = None
        try:
            target = sp.resolve_publish_target(user.entity_id, site.source_path)
            if target is None:
                raise HTTPException(
                    status_code=409,
                    detail="The source is no longer publishable",
                )
            prepared = await asyncio.to_thread(
                sp.prepare_publication,
                user.entity_id,
                target,
            )
            await _require_target_publish_access(
                db,
                user=user,
                target=target,
                included_paths=prepared.included_source_paths,
            )
            result = await sp.publish(
                db,
                entity_id=user.entity_id,
                rel_path=target.root_rel,
                name=site.name,
                created_by_user_id=site.created_by_user_id or user.id,
                manage_as_user=user,
                workspace_id=site.workspace_id,
                connections=dict(site.connections or {}),
                prepared=prepared,
            )
            prepared = None
            return _site_payload(result.site)
        except HTTPException:
            raise
        except SitePublishAccessDenied as exc:
            await db.rollback()
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (OSError, sp.SitePublishError) as exc:
            await db.rollback()
            raise HTTPException(
                status_code=409,
                detail="The source is no longer publishable",
            ) from exc
        finally:
            if prepared is not None:
                await asyncio.to_thread(prepared.cleanup)
    site.status = body.status
    await db.commit()
    return _site_payload(site)


class DomainBody(BaseModel):
    domain: str


class PassBody(BaseModel):
    host: str
    next: str = "/"


@router.post("/{site_id}/pass")
async def site_pass(
    site_id: str,
    body: PassBody,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """A one-time pass to a members-only site, for its member; the address that takes it on the site's host."""
    site = await db.scalar(select(Site).where(Site.id == site_id))
    if not _serving(site) or site.access != "members":
        raise HTTPException(status_code=404, detail="site not found")
    origin = _site_origin_for_host(site, body.host)
    if origin is None:
        raise HTTPException(status_code=422, detail="not an address of this site")
    token_version = int(getattr(user, "token_version", 0) or 0)
    if await sv.may_enter(db, site=site, user_id=user.id, token_version=token_version) is None:
        raise HTTPException(status_code=403, detail={
            "code": "not_a_member", "message": "Only members of this site's Workspace can open it.",
        })
    code = await sv.issue_pass(site_id=site.id, user_id=user.id, token_version=token_version)
    if code is None:
        raise HTTPException(status_code=503, detail="Sign-in is unavailable right now. Try again shortly.")
    query = urlencode({"code": code, "next": sv.safe_next(body.next)})
    return {"url": f"{origin}/__manor/access?{query}", "name": site.name}


async def assign_custom_domain(db: AsyncSession, site: Site, raw: str) -> None:
    """Bind a custom domain to the site (pending until its DNS points here). Raises HTTPException when refused."""
    base = _require_hosting_configured()
    domain = raw.strip().lower().rstrip(".")
    if not _DOMAIN_RE.match(domain):
        raise HTTPException(status_code=422, detail="invalid domain")
    if (base and (domain == base or domain.endswith("." + base))) or domain in _manor_app_hosts():
        raise HTTPException(status_code=422, detail="cannot bind a platform domain")
    taken = await db.scalar(
        select(Site.id).where(Site.custom_domain == domain, Site.id != site.id)
    )
    if taken:
        raise HTTPException(status_code=409, detail="domain already bound to another site")
    if site.custom_domain != domain:
        site.custom_domain = domain
        site.domain_status = "pending"


async def refresh_domain_status(site: Site) -> None:
    """Mark the custom domain active once its DNS points at the sites domain."""
    if not site.custom_domain:
        raise HTTPException(status_code=422, detail="no domain bound")
    if site.domain_status != "active" and await sp.dns_points_at_us(
        site.custom_domain, _sites_domain()
    ):
        site.domain_status = "active"


@router.post("/{site_id}/domain")
async def bind_domain(
    site_id: str,
    body: DomainBody,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    site = await _owned_site(db, site_id, user)
    await assign_custom_domain(db, site, body.domain)
    await db.commit()
    return _site_payload(site)


@router.post("/{site_id}/domain/check")
async def check_domain(
    site_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    site = await _owned_site(db, site_id, user)
    await refresh_domain_status(site)
    await db.commit()
    return _site_payload(site)


@router.delete("/{site_id}/domain")
async def unbind_domain(
    site_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    site = await _owned_site(db, site_id, user)
    site.custom_domain = None
    site.domain_status = None
    await db.commit()
    return _site_payload(site)
