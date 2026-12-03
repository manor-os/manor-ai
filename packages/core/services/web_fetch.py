"""Shared async URL fetcher — single place for HTTP fetch logic.

Used by:
  - Document URL upload (needs raw bytes + content-type)
  - web_fetch tool (needs parsed text/markdown)
  - Google Drive sync, etc.
"""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx

from packages.core.services.dashboard_http import (
    DashboardHttpError,
    create_public_https_transport,
    resolve_public_https_target,
)

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = 30.0
_DEFAULT_MAX_BYTES = 20 * 1024 * 1024
_MAX_REDIRECTS = 5
_DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Manor AI Bot)",
    "Accept": "text/html,application/xhtml+xml,application/pdf,*/*",
}


@dataclass
class FetchResult:
    """Result of an async URL fetch."""
    content: bytes
    content_type: str
    url: str            # final URL after redirects
    status_code: int


class FetchSizeError(ValueError):
    """The remote response exceeded its caller's bounded read policy."""


@dataclass
class FetchStream:
    """Metadata and bounded chunks, valid only inside ``stream_url``."""
    chunks: AsyncIterator[bytes]
    headers: httpx.Headers
    url: str
    status_code: int


async def fetch_url(
    url: str,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    max_bytes: int = _DEFAULT_MAX_BYTES,
    headers: dict[str, str] | None = None,
) -> FetchResult:
    """Fetch a URL asynchronously. Returns raw bytes + metadata.

    Parameters
    ----------
    url : str
        Public HTTP(S) URL to fetch. Private targets are never available.
    timeout : float
        Request timeout in seconds (default 30).
    max_bytes : int
        Reject larger responses while streaming (raises ValueError). Zero or
        negative values use the bounded 20 MiB default, never an unlimited read.
    headers : dict, optional
        Extra headers to merge with defaults.

    Raises
    ------
    httpx.HTTPStatusError
        On non-2xx responses.
    ValueError
        If a target is unsafe, redirects exceed the limit, or the response is
        compressed or too large.
    httpx.TimeoutException
        On timeout.
    """
    async with stream_url(url, timeout=timeout, max_bytes=max_bytes, headers=headers) as result:
        return FetchResult(
            content=b"".join([chunk async for chunk in result.chunks]),
            content_type=result.headers.get("content-type", ""),
            url=result.url,
            status_code=result.status_code,
        )


async def _bounded_chunks(response: httpx.Response, limit: int) -> AsyncIterator[bytes]:
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > limit:
            raise FetchSizeError(f"Response too large (max {limit} bytes)")
        if chunk:
            yield chunk


@asynccontextmanager
async def stream_url(
    url: str,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    max_bytes: int = _DEFAULT_MAX_BYTES,
    headers: dict[str, str] | None = None,
) -> AsyncIterator[FetchStream]:
    """Open a pinned public URL and close upstream even when consumption stops.

    URL, redirect, encoding, and byte limits are identical to ``fetch_url``;
    file-sized consumers can stream without buffering the entire response.
    """
    merged_headers = {**_DEFAULT_HEADERS, **(headers or {})}
    # Keep HTTP routing bound to the pinned target and avoid allocating an
    # unbounded decompressed chunk before the response-size guard can run.
    merged_headers = {
        key: value for key, value in merged_headers.items()
        if key.lower() not in {"host", "accept-encoding"}
    }
    merged_headers["Accept-Encoding"] = "identity"
    limit = max_bytes if max_bytes > 0 else _DEFAULT_MAX_BYTES
    current_url = url
    cookies = httpx.Cookies()
    for redirect_count in range(_MAX_REDIRECTS + 1):
        try:
            target = await resolve_public_https_target(
                current_url, allow_http=True, allow_nonstandard_port=True,
            )
        except (DashboardHttpError, ValueError) as exc:
            raise ValueError("Only public HTTP(S) URLs can be fetched") from exc

        # Resolve and pin each redirect independently. Neither a DNS change
        # between validation and connect nor an HTTP proxy may bypass the gate.
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            transport=create_public_https_transport(target),
            cookies=cookies,
        ) as client:
            async with client.stream("GET", target.url, headers=merged_headers) as resp:
                # Each pinned hop needs a fresh transport, not a fresh session.
                # Preserve server cookies through httpx's domain/path/secure policy.
                cookies = client.cookies
                if resp.has_redirect_location:
                    if redirect_count == _MAX_REDIRECTS:
                        raise ValueError("Too many public URL redirects")
                    next_url = resp.url.join(resp.headers["location"])
                    origin = (resp.url.scheme, resp.url.host, resp.url.port)
                    next_origin = (next_url.scheme, next_url.host, next_url.port)
                    if next_origin != origin:
                        merged_headers = {
                            key: value for key, value in merged_headers.items()
                            if key.lower() not in {"authorization", "cookie", "proxy-authorization"}
                        }
                    current_url = str(next_url)
                    continue

                resp.raise_for_status()
                if resp.headers.get("content-encoding", "").strip().lower() not in {"", "identity"}:
                    raise ValueError("Compressed responses are not supported by the bounded URL reader")
                content_length = resp.headers.get("content-length", "")
                if content_length.isdecimal() and int(content_length) > limit:
                    raise FetchSizeError(f"Response too large (max {limit} bytes)")
                yield FetchStream(
                    chunks=_bounded_chunks(resp, limit),
                    headers=resp.headers,
                    url=str(resp.url),
                    status_code=resp.status_code,
                )
                return

    raise ValueError("Too many public URL redirects")
