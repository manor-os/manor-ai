import logging
import io
import json
import sys

import httpx
import pytest
from uvicorn.logging import AccessFormatter

from packages.core.observability.log_redaction import (
    SensitiveQueryStringFilter,
    install_sensitive_log_filter,
    redact_sensitive_log_text,
)


def test_redacts_sensitive_query_values_from_text():
    text = (
        '192.0.2.1 - "WebSocket /ws?token=jwt-secret&workspace_id=ok'
        '&access_token=oauth-secret&code=auth-code&ticket=download-secret'
        '&TICKET=uppercase-secret HTTP/1.1" [accepted]'
    )

    redacted = redact_sensitive_log_text(text)

    assert "jwt-secret" not in redacted
    assert "oauth-secret" not in redacted
    assert "auth-code" not in redacted
    assert "download-secret" not in redacted
    assert "uppercase-secret" not in redacted
    assert "workspace_id=ok" in redacted
    assert "token=<redacted>" in redacted
    assert "access_token=<redacted>" in redacted
    assert "code=<redacted>" in redacted
    assert "ticket=<redacted>" in redacted
    assert "TICKET=<redacted>" in redacted


def test_redacts_a_jwt_under_any_name():
    from base64 import urlsafe_b64encode
    from packages.core.services.sensitive_data import redact_sensitive_text

    def encoded(text):
        return urlsafe_b64encode(text.encode()).decode().rstrip("=")

    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyLTEifQ.c2lnbmF0dXJlLXZhbHVl"
    lines = (
        f'127.0.0.1:1 - "GET /api/v1/auth/me?jwt={jwt}&page=2 HTTP/1.1" 401',
        f"upstream rejected credential {jwt} for user-1",
        f'{{"session": "{jwt}"}}',
    )

    for line in lines:
        redacted = redact_sensitive_log_text(line)
        assert jwt not in redacted and "eyJzdWIi" not in redacted
    assert "page=2" in redact_sensitive_log_text(lines[0])
    assert "for user-1" in redact_sensitive_log_text(lines[1])

    # Claims can be empty, JSON can carry whitespace, and encrypted JWTs have
    # five segments (a direct-encryption key segment can itself be empty).
    short = ".".join((encoded('{"alg":"HS256"}'), encoded("{}"), "c2ln"))
    spaced = ".".join((encoded(' \n{\n "alg": "HS256"\n}\n'), encoded("{}"), "c2ln"))
    encrypted = ".".join((encoded('{"alg":"dir","enc":"A256GCM"}'), "", "aXY", "cGF5bG9hZA", "dGFn"))
    for value in (short, spaced, encrypted):
        assert redact_sensitive_log_text(f"opaque={value}&page=2") == "opaque=<redacted>&page=2"
    assert redact_sensitive_text(short, replacement="[hidden]") == "[hidden]"
    assert redact_sensitive_log_text(f"error.{short}") == "error.<redacted>"

    # Ordinary dotted names and JSON without a JOSE algorithm are not credentials.
    ordinary = "standalone.example.test packages.core.services"
    assert redact_sensitive_log_text(ordinary) == ordinary
    not_jwt = ".".join((encoded('{"name":"report"}'), "part", "txt"))
    assert redact_sensitive_log_text(not_jwt) == not_jwt


def test_log_filter_redacts_headers_passwords_and_private_keys():
    secrets = ["dummy-bearer-secret", "dummy-password-secret", "dummy-cookie-secret", "dummy-private-key-secret"]
    text = "\n".join([
        f"Authorization: Bearer {secrets[0]}",
        f"password={secrets[1]}",
        f"Cookie: session={secrets[2]}",
        "-----BEGIN PRIVATE KEY-----",  # Dummy PEM fixture; the payload is not a real key.
        secrets[3],
        "-----END PRIVATE KEY-----",
        "request_id=review-safe-request",
    ])
    record = logging.LogRecord("httpx", logging.WARNING, __file__, 1, "%s", (text,), None)
    assert SensitiveQueryStringFilter().filter(record)
    rendered = logging.Formatter().format(record)
    assert all(value not in rendered for value in secrets)
    assert "request_id=review-safe-request" in rendered


@pytest.mark.parametrize("serialize", [json.dumps, repr], ids=["json", "python-repr"])
def test_log_filter_redacts_quoted_header_values_without_losing_context(serialize):
    text = serialize({
        "headers": {
            "Cookie": 'manor_refresh=TEST_REFRESH_SECRET; other="TEST_OTHER_COOKIE"',
            "Authorization": "Basic TEST_BASIC_CREDENTIAL",
            "Proxy-Authorization": "Bearer TEST_PROXY_CREDENTIAL",
            "Set-Cookie": "manor_refresh=TEST_SET_COOKIE; Path=/; HttpOnly",
        },
        "request_id": "review-safe-request",
    })
    record = logging.LogRecord("httpx", logging.WARNING, __file__, 1, "%s", (text,), None)
    assert SensitiveQueryStringFilter().filter(record)
    rendered = logging.Formatter().format(record)
    assert "TEST_" not in rendered
    assert "request_id" in rendered
    assert "review-safe-request" in rendered


def test_redacts_sensitive_query_values_from_log_record_args():
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "WebSocket %s" [accepted]',
        args=("127.0.0.1:1234", "/ws?token=jwt-secret&tab=goals"),
        exc_info=None,
    )

    assert SensitiveQueryStringFilter().filter(record) is True

    rendered = record.getMessage()
    assert "jwt-secret" not in rendered
    assert "token=<redacted>" in rendered
    assert "tab=goals" in rendered


@pytest.mark.parametrize("cached_traceback", [False, True], ids=["exc-info", "exc-text"])
@pytest.mark.parametrize(
    ("path", "secret", "redacted_query", "context"),
    [
        ("/ws?token=jwt-secret&workspace_id=ok", "jwt-secret", "token=<redacted>", "workspace_id=ok"),
        (
            "/api/v1/chat/rooms/group/file-downloads?ticket=download-secret&archive=true",
            "download-secret", "ticket=<redacted>", "archive=true",
        ),
    ],
    ids=["websocket", "group-download"],
)
def test_uvicorn_access_formatter_keeps_required_arguments_after_redaction(
    path, secret, redacted_query, context, cached_traceback,
):
    try:
        raise ValueError("password=access-exception-secret")
    except ValueError:
        exc_info = sys.exc_info()
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=(
            "127.0.0.1:1234",
            "GET",
            path,
            "1.1",
            200,
        ),
        exc_info=exc_info,
    )
    if cached_traceback:
        record.exc_text = logging.Formatter().formatException(exc_info)
    record.stack_info = "client_secret=access-stack-secret"

    assert SensitiveQueryStringFilter().filter(record) is True

    rendered = AccessFormatter(
        '%(client_addr)s - "%(request_line)s" %(status_code)s'
    ).format(record)
    assert secret not in rendered
    assert redacted_query in rendered
    assert context in rendered
    assert "GET" in rendered
    assert "200 OK" in rendered
    assert "ValueError" in rendered
    assert "access-exception-secret" not in rendered
    assert "access-stack-secret" not in rendered


def test_filter_installed_on_uvicorn_websocket_logger():
    install_sensitive_log_filter()
    filters = logging.getLogger("uvicorn.error").filters

    assert any(isinstance(item, SensitiveQueryStringFilter) for item in filters)


@pytest.mark.parametrize(
    ("message", "arguments"),
    [
        ("HTTP Request: %s", (httpx.URL("https://example.test/query?apikey=secret-value&symbol=IBM"),)),
        ("apikey=%s count=%04d", ("secret-value", 7)),
        ("apikey=%(key)s", ({"key": "secret-value"},)),
    ],
)
def test_filter_redacts_rendered_format_arguments(message, arguments):
    record = logging.LogRecord("httpx", logging.INFO, __file__, 1, message, arguments, None)
    assert SensitiveQueryStringFilter().filter(record)
    rendered = record.getMessage()
    assert "secret-value" not in rendered
    assert "<redacted>" in rendered
    if "count=" in message:
        assert "count=0007" in rendered


def test_payment_provider_diagnostics_redact_bare_stripe_secrets():
    credentials = (
        "sk_test_" + "SyntheticCase000001",
        "sk_live_" + "SyntheticCase000002",
        "whsec_" + "SyntheticCase000003",
    )
    diagnostic = "Provider rejected " + ", ".join(credentials) + " for pi_synthetic"

    assert redact_sensitive_log_text(diagnostic) == (
        "Provider rejected <redacted>, <redacted>, <redacted> for pi_synthetic"
    )
    record = logging.LogRecord(
        "billing", logging.ERROR, __file__, 1, "Failure: %s", (diagnostic,), None
    )
    assert SensitiveQueryStringFilter().filter(record)
    assert record.getMessage() == (
        "Failure: Provider rejected <redacted>, <redacted>, <redacted> for pi_synthetic"
    )


def test_filter_redacts_traceback_and_stack_info():
    try:
        raise ValueError("failed https://example.test/?apikey=secret-value&ticket=exception-ticket")
    except ValueError:
        exc_info = sys.exc_info()
    record = logging.LogRecord("uvicorn.error", logging.ERROR, __file__, 1, "request failed", (), exc_info)
    record.stack_info = "request https://example.test/?api_key=stack-secret&ticket=stack-ticket"
    assert SensitiveQueryStringFilter().filter(record)
    formatted = logging.Formatter().format(record)
    assert "secret-value" not in formatted
    assert "stack-secret" not in formatted
    assert "exception-ticket" not in formatted
    assert "stack-ticket" not in formatted
    assert "ValueError" in formatted


@pytest.mark.parametrize("signal_name", ["after_setup_logger", "after_setup_task_logger"])
def test_celery_logging_signals_install_idempotent_filters(signal_name):
    from celery import signals
    import packages.core.celery_app  # noqa: F401

    logger = logging.Logger("review-test-worker", level=logging.INFO)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger.addHandler(handler)
    for _ in range(2):
        getattr(signals, signal_name).send(sender=None, logger=logger)
    logger.info("apikey=%s", "worker-secret")
    assert "worker-secret" not in stream.getvalue()
    assert "<redacted>" in stream.getvalue()
    assert sum(isinstance(item, SensitiveQueryStringFilter) for item in handler.filters) == 1
