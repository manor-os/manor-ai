"""The shared URL reader enforces its network and response-size boundaries."""
from __future__ import annotations

import httpx
import pytest

from packages.core.services import dashboard_http, web_fetch

pytestmark = [pytest.mark.unit, pytest.mark.oss_regression]


def _http_boundary(monkeypatch, handler, *, addresses=None):
    requests: list[httpx.Request] = []
    options: list[dict] = []
    resolutions: list[tuple[str, int]] = []
    original_client = httpx.AsyncClient

    def resolve(host, port, **_kwargs):
        resolutions.append((host, port))
        ips = (addresses or {}).get(host, ["93.184.216.34"])
        return [(None, None, None, None, (ip, port)) for ip in ips]

    def respond(request):
        requests.append(request)
        return handler(request)

    def client_factory(*args, **kwargs):
        options.append(dict(kwargs))
        kwargs["transport"] = httpx.MockTransport(respond)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(dashboard_http.socket, "getaddrinfo", resolve)
    monkeypatch.setattr(web_fetch.httpx, "AsyncClient", client_factory)
    return requests, options, resolutions


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["http://example.com/page", "https://example.com:8443/page"])
async def test_fetch_url_keeps_public_http_and_https_support(monkeypatch, url):
    requests, options, resolutions = _http_boundary(
        monkeypatch,
        lambda request: httpx.Response(200, headers={"content-type": "text/plain"}, content=b"public page"),
    )
    result = await web_fetch.fetch_url(url)
    assert (result.content, result.content_type, result.url, result.status_code) == (
        b"public page", "text/plain", url, 200,
    )
    assert len(requests) == 1
    assert resolutions == [("example.com", 80 if url.startswith("http:") else 8443)]
    assert options[0]["follow_redirects"] is False
    assert options[0]["trust_env"] is False
    assert isinstance(options[0]["transport"], httpx.AsyncHTTPTransport)


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "http://169.254.169.254/latest/meta-data",
    "https://127.0.0.1/private",
    "http://localhost/private",
    "https://user:password@example.com/page",
])
async def test_fetch_url_rejects_unsafe_literal_before_request(monkeypatch, url):
    requests, _options, _resolutions = _http_boundary(
        monkeypatch, lambda request: httpx.Response(200, content=b"private data"),
    )
    with pytest.raises(ValueError, match="public HTTP"):
        await web_fetch.fetch_url(url)
    assert requests == []


@pytest.mark.asyncio
async def test_fetch_url_rejects_mixed_private_dns_before_request(monkeypatch):
    requests, _options, _resolutions = _http_boundary(
        monkeypatch, lambda request: httpx.Response(200, content=b"private data"),
        addresses={"example.com": ["93.184.216.34", "10.0.0.1"]},
    )
    with pytest.raises(ValueError, match="public HTTP"):
        await web_fetch.fetch_url("https://example.com/page")
    assert requests == []


@pytest.mark.asyncio
async def test_fetch_url_checks_redirect_target_before_connecting(monkeypatch):
    requests, _options, resolutions = _http_boundary(
        monkeypatch,
        lambda request: httpx.Response(302, headers={"location": "https://internal.example/secret"})
        if request.url.host == "example.com" else httpx.Response(200, content=b"private data"),
        addresses={"internal.example": ["10.0.0.1"]},
    )
    with pytest.raises(ValueError, match="public HTTP"):
        await web_fetch.fetch_url("https://example.com/page")
    assert [request.url.host for request in requests] == ["example.com"]
    assert resolutions == [("example.com", 443), ("internal.example", 443)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("redirect_url", "expected_cookie"), [
    pytest.param("https://example.com/file", "download_session=synthetic", id="same-origin"),
    pytest.param("https://other.example/file", None, id="cross-origin"),
    pytest.param("https://example.com/other", None, id="outside-cookie-path"),
    pytest.param("http://example.com/file", None, id="secure-cookie-downgrade"),
])
async def test_fetch_url_follows_public_redirect_without_forwarding_credentials(
    monkeypatch, redirect_url, expected_cookie,
):
    def respond(request):
        if request.url.path == "/start":
            return httpx.Response(302, headers={
                "location": redirect_url,
                "set-cookie": "download_session=synthetic; Domain=example.com; Path=/file; Secure",
            })
        return httpx.Response(
            200 if request.headers.get("cookie") == expected_cookie else 403,
            content=b"final page",
        )

    requests, _options, resolutions = _http_boundary(
        monkeypatch, respond,
    )
    headers = {"Authorization": "Bearer test-only", "Proxy-Authorization": "proxy-test-only", "X-Source": "reader"}
    if redirect_url.startswith("https://other.example"):
        headers["Cookie"] = "caller_session=test-only"
    result = await web_fetch.fetch_url("https://example.com/start", headers=headers)
    assert result.url == redirect_url
    assert result.content == b"final page"
    destination = httpx.URL(redirect_url)
    assert resolutions == [("example.com", 443), (destination.host, destination.port or (80 if destination.scheme == "http" else 443))]
    assert requests[0].headers["authorization"] == "Bearer test-only"
    same_origin = destination.host == "example.com" and destination.scheme == "https"
    for name in ("authorization", "proxy-authorization"):
        assert requests[1].headers.get(name) == (requests[0].headers[name] if same_origin else None)
    assert requests[1].headers.get("cookie") == expected_cookie
    assert requests[1].headers["x-source"] == "reader"


@pytest.mark.asyncio
async def test_fetch_url_bounds_redirect_chain(monkeypatch):
    requests, _options, _resolutions = _http_boundary(
        monkeypatch, lambda request: httpx.Response(302, headers={"location": "/again"}),
    )
    with pytest.raises(ValueError, match="redirect"):
        await web_fetch.fetch_url("https://example.com/start")
    assert len(requests) <= 6


@pytest.mark.asyncio
@pytest.mark.parametrize("advertised_size", [False, True])
async def test_fetch_url_stops_before_consuming_oversized_body(monkeypatch, advertised_size):
    consumed: list[str] = []

    class OversizedBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            consumed.append("first")
            yield b"abcd"
            consumed.append("over-limit")
            yield b"e"
            raise AssertionError("Reader continued after its size limit")

    _http_boundary(
        monkeypatch, lambda request: httpx.Response(
            200, headers={"content-length": "100"} if advertised_size else {}, stream=OversizedBody(),
        ),
    )
    with pytest.raises(ValueError, match="too large"):
        await web_fetch.fetch_url("https://example.com/page", max_bytes=4)
    assert consumed == ([] if advertised_size else ["first", "over-limit"])


@pytest.mark.asyncio
async def test_fetch_url_default_is_bounded(monkeypatch):
    _http_boundary(
        monkeypatch, lambda request: httpx.Response(
            200, headers={"content-length": str(1024 ** 3)}, content=b"small placeholder",
        ),
    )
    with pytest.raises(ValueError, match="too large"):
        await web_fetch.fetch_url("https://example.com/page")


@pytest.mark.asyncio
async def test_fetch_url_rejects_compression_before_reading_body(monkeypatch):
    class UnreadableCompressedBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            raise AssertionError("Compressed response body must not be read or decompressed")
            yield b""

    requests, _options, _resolutions = _http_boundary(
        monkeypatch, lambda request: httpx.Response(
            200, headers={"content-encoding": "gzip"}, stream=UnreadableCompressedBody(),
        ),
    )
    with pytest.raises(ValueError, match="Compressed responses"):
        await web_fetch.fetch_url("https://example.com/page", headers={"aCcEpT-EnCoDiNg": "gzip"})
    assert requests[0].headers["accept-encoding"] == "identity"
