from __future__ import annotations

import json
from types import SimpleNamespace

import jwt
import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from starlette.requests import Request

from apps.api.main import _cors_allowed_origins, redact_sensitive_log_text
from apps.api.routers.filesystem import _signed_file_response_metadata
from packages.core.credentials import Requester
from packages.core.credentials.audit import NullAuditSink
from packages.core.credentials.dev_provider import DevKeyProvider
from packages.core.credentials.service import CredentialService
from packages.core.services import auth_rate_limit
from packages.core.services.auth_service import create_access_token, validate_password_strength
from packages.core.services.email_verification_service import _generate_code
from packages.core.services.upload_security import (
    UploadSecurityError,
    inspect_upload_content,
    validate_upload_header,
)
from packages.core.services.oauth_account_credentials import clear_oauth_account_tokens


def test_access_tokens_are_bounded_unique_and_strictly_scoped():
    first = create_access_token(
        "user-1",
        "entity-1",
        "owner",
        remember=True,
        token_version=7,
        mfa_authenticated=True,
    )
    second = create_access_token("user-1", "entity-1", "owner", remember=True, token_version=7)

    claims = jwt.decode(
        first,
        options={"verify_signature": False, "verify_aud": False},
    )
    assert claims["iss"] == "manor-api"
    assert claims["aud"] == "manor-api"
    assert claims["token_version"] == 7
    assert claims["amr"] == ["mfa"]
    assert claims["exp"] - claims["iat"] <= 24 * 60 * 60
    assert claims["jti"] != jwt.decode(
        second,
        options={"verify_signature": False, "verify_aud": False},
    )["jti"]


def test_cloud_jwt_secret_gate_rejects_short_and_shipped_values():
    from packages.core.config import is_insecure_jwt_secret

    assert is_insecure_jwt_secret("")
    assert is_insecure_jwt_secret("short")
    assert is_insecure_jwt_secret("replace-with-openssl-rand-hex-32")
    # A shipped placeholder long enough to pass the length check.
    assert is_insecure_jwt_secret("replace-with-a-strong-random-secret")
    assert not is_insecure_jwt_secret("a" * 32)


@pytest.mark.parametrize(
    ("deployment_mode", "secret", "refused"),
    [
        ("cloud", "", True),
        ("cloud", "dev-secret-change-in-production-32-bytes", True),
        ("cloud", "k" * 32, False),
        ("oss", "dev-secret-change-in-production-32-bytes", False),
    ],
    ids=["cloud-empty", "cloud-placeholder", "cloud-strong", "oss-placeholder"],
)
def test_celery_worker_startup_enforces_cloud_jwt_secret_gate(
    monkeypatch, deployment_mode, secret, refused
):
    """A worker signing approvals with a placeholder secret must not boot."""
    import packages.core.celery_app  # noqa: F401 - connects the receiver
    import packages.core.config as config_mod
    from celery.signals import worker_init

    monkeypatch.setattr(
        config_mod,
        "get_settings",
        lambda: SimpleNamespace(JWT_SECRET_KEY=secret, DEPLOYMENT_MODE=deployment_mode),
    )

    # Dispatch through Celery's signal: it swallows ordinary receiver
    # exceptions, so only an escaping SystemExit proves the worker stops.
    if refused:
        with pytest.raises(SystemExit, match="refusing to start in cloud mode"):
            worker_init.send(sender=None)
    else:
        responses = worker_init.send(sender=None)
        assert not [r for _, r in responses if isinstance(r, BaseException)]


def test_production_password_policy_rejects_short_and_common_passwords(monkeypatch):
    monkeypatch.setenv("PASSWORD_POLICY_ENFORCED", "true")
    with pytest.raises(ValueError, match="at least 12"):
        validate_password_strength("short")
    with pytest.raises(ValueError, match="commonly breached"):
        validate_password_strength("password1234")
    validate_password_strength("correct horse battery staple")


def test_email_verifiers_are_alphanumeric_and_do_not_regress_to_six_digits():
    for _ in range(100):
        code = _generate_code()
        assert len(code) == 8
        assert code.isalnum()
        assert any(character.isalpha() for character in code)
        assert any(character.isdigit() for character in code)


def test_sensitive_log_redaction_covers_codes_tokens_and_query_strings():
    value = (
        "GET /callback?code=oauth-code&access_token=access-value "
        "verification code for user@example.com: A2B3C4D5"
    )
    redacted = redact_sensitive_log_text(value)
    assert "oauth-code" not in redacted
    assert "access-value" not in redacted
    assert "A2B3C4D5" not in redacted
    assert redacted.count("<redacted>") == 3


def test_cloud_cors_defaults_to_the_first_party_app(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_MODE", "cloud")
    monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)
    monkeypatch.setenv("APP_URL", "https://app.manorai.xyz/")
    assert _cors_allowed_origins() == ["https://app.manorai.xyz"]


@pytest.mark.parametrize(
    "origin",
    [
        "*",
        "null",
        "https://*.example.com",
        "http://app.example.com",
        "http://127.0.0.1",
        "http://10.0.0.1",
    ],
)
def test_cloud_cors_rejects_unsafe_configured_origins(monkeypatch, origin):
    monkeypatch.setenv("DEPLOYMENT_MODE", "cloud")
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", origin)
    with pytest.raises(RuntimeError, match="CORS|HTTPS"):
        _cors_allowed_origins()


def test_cloud_cors_allows_a_hostless_public_ipv4_for_lb_bootstrap(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_MODE", "cloud")
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "http://146.190.0.195")
    assert _cors_allowed_origins() == ["http://146.190.0.195"]




def test_active_content_is_forced_to_download(tmp_path):
    path = tmp_path / "payload.svg"
    path.write_text("<svg/>", encoding="utf-8")
    media_type, headers = _signed_file_response_metadata(path, "image/svg+xml")
    assert media_type == "application/octet-stream"
    assert headers["Content-Disposition"].startswith("attachment;")
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert "sandbox" in headers["Content-Security-Policy"]


def test_upload_gate_rejects_disguised_executables_and_bad_magic():
    with pytest.raises(UploadSecurityError, match="Executable"):
        validate_upload_header(filename="photo.png", header=b"MZ" + b"0" * 20)
    with pytest.raises(UploadSecurityError, match="does not match"):
        validate_upload_header(filename="report.pdf", header=b"not a pdf")
    assert validate_upload_header(
        filename="photo.png",
        header=b"\x89PNG\r\n\x1a\n" + b"0" * 20,
        declared_content_type="image/png",
    ) == "image/png"


def test_strict_upload_contexts_confirm_media_content_and_their_own_allowlist():
    # Catches: a narrow context (package asset, showcase, recording) typing
    # audio/video by name alone, or accepting types outside its allowlist.
    from packages.core.services.upload_security import (
        BLUEPRINT_ASSET_EXTENSIONS,
        RECORDING_UPLOAD_EXTENSIONS,
    )

    mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isommp41"
    webm = b"\x1a\x45\xdf\xa3" + b"\x00" * 12
    strict = {"allowed_extensions": BLUEPRINT_ASSET_EXTENSIONS, "strict_signatures": True}
    assert validate_upload_header(filename="clip.mp4", header=mp4, **strict) == "video/mp4"
    assert validate_upload_header(filename="take.wav", header=b"RIFF\x00\x00\x00\x00WAVEfmt ", **strict).startswith("audio/")
    for filename, header in (
        ("clip.mp4", b"<script>alert(1)</script>"),
        ("take.mp3", b"#!/bin/sh\n"),
        ("deck.ppt", b"PK\x03\x04"),
    ):
        with pytest.raises(UploadSecurityError, match="does not match"):
            validate_upload_header(filename=filename, header=header, **strict)
    with pytest.raises(UploadSecurityError, match="Unsupported"):
        validate_upload_header(filename="page.html", header=b"<html>", **strict)
    assert validate_upload_header(
        filename="tab.webm", header=webm, allowed_extensions=RECORDING_UPLOAD_EXTENSIONS, strict_signatures=True,
    ) == "video/webm"
    with pytest.raises(UploadSecurityError, match="Unsupported"):
        validate_upload_header(
            filename="tab.mp4", header=mp4, allowed_extensions=RECORDING_UPLOAD_EXTENSIONS, strict_signatures=True,
        )


def test_upload_gate_accepts_valid_webp_without_system_mime_registration(monkeypatch):
    from packages.core.services import upload_security

    monkeypatch.setattr(upload_security.mimetypes, "guess_type", lambda _name: (None, None))

    assert validate_upload_header(
        filename="jr-test-harbor-lights.webp",
        header=b"RIFF\x00\x00\x00\x00WEBP" + b"VP8 " + b"0" * 20,
        declared_content_type="image/webp",
    ) == "image/webp"


@pytest.mark.asyncio
async def test_required_malware_scanner_fails_closed(monkeypatch):
    from packages.core.services import upload_security

    monkeypatch.setattr(upload_security, "_av_required", lambda: True)
    monkeypatch.delenv("CLAMAV_HOST", raising=False)
    with pytest.raises(UploadSecurityError) as raised:
        await inspect_upload_content(b"hello", filename="note.txt", declared_content_type="text/plain")
    assert raised.value.status_code == 503

    # A scanner that stops answering still fails closed, and says the file can simply be sent again.
    # An unreachable scanner fails within seconds, not after the long scan timeout.
    connect_timeouts = []

    def stalled(*_args, timeout=None, **_kwargs):
        connect_timeouts.append(timeout)
        raise TimeoutError("timed out")

    monkeypatch.setenv("CLAMAV_HOST", "clamav.invalid")
    monkeypatch.setenv("CLAMAV_TIMEOUT_SECONDS", "300")
    monkeypatch.setattr(upload_security.socket, "create_connection", stalled)
    with pytest.raises(UploadSecurityError) as raised:
        await inspect_upload_content(b"hello", filename="note.txt", declared_content_type="text/plain")
    assert raised.value.status_code == 503
    assert connect_timeouts and 0 < connect_timeouts[0] <= 10
    assert str(raised.value) == upload_security.SCAN_UNAVAILABLE_MESSAGE
    assert "Try uploading it again" in str(raised.value)


@pytest.fixture(scope="module")
def clamav_tls_certificates(tmp_path_factory):
    """Test-owned CA/leaf material; the real TLS verifier is never replaced."""
    from datetime import datetime, timedelta, timezone
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    directory = tmp_path_factory.mktemp("clamav-tls")
    now = datetime.now(timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ClamAV test CA")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name)
          .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(hours=1))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
          .sign(ca_key, hashes.SHA256()))
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "scanner.example.test")]))
            .issuer_name(ca_name).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("scanner.example.test")]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256()))
    ca_path, cert_path, key_path = (directory / name for name in ("ca.pem", "server.pem", "server.key"))
    ca_path.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    key_path.chmod(0o600)
    return ca_path, cert_path, key_path


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("case", [
    "benign", "plaintext", "infected", "scanner-error", "unknown-ca", "wrong-name", "handshake-timeout", "response-timeout",
])
async def test_clamav_verified_tls_gates_uploads(monkeypatch, clamav_tls_certificates, case):
    import socket
    import ssl
    import struct
    import threading
    from packages.core.services import upload_security

    ca_path, cert_path, key_path = clamav_tls_certificates
    for name in ("CLAMAV_TLS_CA_FILE", "CLAMAV_TLS_SERVER_NAME", "SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAMAV_HOST", "scanner.example.test")
    monkeypatch.setenv("CLAMAV_PORT", "3310")
    monkeypatch.setenv("CLAMAV_TLS_ENABLED", "" if case == "plaintext" else "true")
    monkeypatch.setenv("CLAMAV_TIMEOUT_SECONDS", "0.2" if "timeout" in case else "3")
    monkeypatch.setenv("UPLOAD_AV_REQUIRED", "false")
    # Certificate and timeout failures must be closed even for optional OSS AV.
    mode = "cloud" if case in {"benign", "plaintext", "infected", "scanner-error"} else "oss"
    monkeypatch.setattr(upload_security, "get_settings", lambda: SimpleNamespace(DEPLOYMENT_MODE=mode))
    if case not in {"unknown-ca", "plaintext"}:
        monkeypatch.setenv("CLAMAV_TLS_CA_FILE", str(ca_path))
    if case == "wrong-name":
        monkeypatch.setenv("CLAMAV_TLS_SERVER_NAME", "wrong.example.test")
    elif case == "benign":
        # The configured identity can differ from the TCP address, without
        # disabling certificate checks or relying on reverse DNS.
        monkeypatch.setenv("CLAMAV_HOST", "127.0.0.1")
        monkeypatch.setenv("CLAMAV_TLS_SERVER_NAME", "scanner.example.test")

    payload = b"hello" if case != "infected" else (
        b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
    )
    client_socket, peer_socket = socket.socketpair()
    peer_socket.settimeout(3)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    received, attempts, server_errors, protocol_versions = [], [], [], []
    stop = threading.Event()

    def receive_exact(client, size):
        data = b""
        while len(data) < size:
            chunk = client.recv(size - len(data))
            if not chunk:
                raise AssertionError("ClamAV client ended a frame early")
            data += chunk
        return data

    def server():
        try:
            if case == "handshake-timeout":
                stop.wait(4)
                return
            with (peer_socket if case == "plaintext" else context.wrap_socket(peer_socket, server_side=True)) as secured:
                if case != "plaintext":
                    protocol_versions.append(secured.version())
                assert receive_exact(secured, len(b"zINSTREAM\x00")) == b"zINSTREAM\x00"
                chunks = []
                while size := struct.unpack(">I", receive_exact(secured, 4))[0]:
                    assert size <= 256 * 1024
                    chunks.append(receive_exact(secured, size))
                received.append(b"".join(chunks))
                if case == "response-timeout":
                    stop.wait(4)
                    return
                # This fixture models clamd's protocol verdict, not its real
                # malware engine or deployed signature database.
                response = {
                    "infected": b"stream: Eicar-Test-Signature FOUND\x00",
                    "scanner-error": b"stream: scanner ERROR\x00",
                }.get(case, b"stream: OK\x00")
                secured.sendall(response)
        except ssl.SSLError as error:
            if case not in {"unknown-ca", "wrong-name"}:
                server_errors.append(error)
        except BaseException as error:
            server_errors.append(error)

    def connect(address, *, timeout):
        attempts.append(address)
        assert len(attempts) == 1, "No plaintext retry is permitted"
        assert address == (("127.0.0.1" if case == "benign" else "scanner.example.test"), 3310)
        return client_socket

    # Replace only external TCP connection setup with a private socket pair;
    # real TLS, hostname/CA checks and the actual upload gate execute.
    monkeypatch.setattr(upload_security.socket, "create_connection", connect)
    thread = threading.Thread(target=server, daemon=True)
    thread.start()
    try:
        if case in {"benign", "plaintext"}:
            assert await inspect_upload_content(payload, filename="note.txt") == "text/plain"
        else:
            with pytest.raises(UploadSecurityError) as raised:
                await inspect_upload_content(payload, filename="note.txt")
            assert raised.value.status_code == (400 if case == "infected" else 503)
            if case in {"unknown-ca", "wrong-name"}:
                assert isinstance(raised.value.__cause__, ssl.SSLCertVerificationError)
                assert not received
            if "timeout" in case:
                assert isinstance(raised.value.__cause__, TimeoutError)
    finally:
        stop.set()
        client_socket.close()
        thread.join(timeout=4)
        peer_socket.close()
    assert not thread.is_alive()
    assert not server_errors
    assert len(attempts) == 1
    if case in {"benign", "plaintext", "infected", "scanner-error", "response-timeout"}:
        assert received == [payload]
        if case != "plaintext":
            assert protocol_versions[0] in {"TLSv1.2", "TLSv1.3"}


@pytest.mark.asyncio
@pytest.mark.parametrize("configuration", [
    {"CLAMAV_TLS_ENABLED": "true"},  # missing host
    {"CLAMAV_TLS_ENABLED": "treu", "CLAMAV_HOST": "scanner.example.test"},
    {"CLAMAV_TLS_ENABLED": "false", "CLAMAV_TLS_SERVER_NAME": "scanner.example.test"},
    {"CLAMAV_TLS_ENABLED": "false", "CLAMAV_TLS_CA_FILE": "/nonexistent/clamav-ca.pem"},
    {"CLAMAV_TLS_ENABLED": "true", "CLAMAV_HOST": "scanner.example.test",
     "CLAMAV_TLS_CA_FILE": "/nonexistent/clamav-ca.pem"},
    {"CLAMAV_TLS_ENABLED": "true", "CLAMAV_HOST": "scanner.example.test", "CLAMAV_PORT": "invalid"},
    {"CLAMAV_TLS_ENABLED": "true", "CLAMAV_HOST": "scanner.example.test", "CLAMAV_TIMEOUT_SECONDS": "nan"},
])
async def test_clamav_invalid_tls_configuration_never_skips_optional_scan(monkeypatch, configuration):
    from packages.core.services import upload_security

    for name in ("CLAMAV_HOST", "CLAMAV_TLS_ENABLED", "CLAMAV_TLS_CA_FILE", "CLAMAV_TLS_SERVER_NAME"):
        monkeypatch.delenv(name, raising=False)
    for name, value in configuration.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("UPLOAD_AV_REQUIRED", "false")
    monkeypatch.setattr(upload_security, "get_settings", lambda: SimpleNamespace(DEPLOYMENT_MODE="oss"))

    def no_connection(*_args, **_kwargs):
        pytest.fail("Invalid TLS configuration must be rejected before connecting")

    monkeypatch.setattr(upload_security.socket, "create_connection", no_connection)
    with pytest.raises(UploadSecurityError) as raised:
        await inspect_upload_content(b"hello", filename="note.txt")
    assert raised.value.status_code == 503


def test_oauth_account_tokens_encrypt_and_clear_legacy_columns():
    service = CredentialService(
        DevKeyProvider(key=Fernet.generate_key().decode("ascii")),
        audit_sink=NullAuditSink(),
    )
    account = SimpleNamespace(
        id="oauth-1",
        user_id="user-1",
        provider="google",
        access_token="plain-access",
        refresh_token="plain-refresh",
        credential_ref=None,
        credential_scheme="legacy_columns",
    )
    service.store_oauth_account(
        account,
        {"access_token": "secret-access", "refresh_token": "secret-refresh"},
    )
    assert account.access_token is None
    assert account.refresh_token is None
    assert account.credential_ref.startswith("dev:v1:")
    assert "secret-access" not in account.credential_ref
    assert service.lease_oauth_account(
        account,
        requester=Requester(kind="test", id="casa"),
        reason="security-test",
    ) == {"access_token": "secret-access", "refresh_token": "secret-refresh"}

    clear_oauth_account_tokens(account)
    assert account.credential_ref is None
    assert account.access_token is None
    assert account.refresh_token is None


def test_totp_secrets_are_sealed_per_user_and_legacy_plaintext_still_reads():
    from packages.core.credentials import CredentialDecryptError

    service = CredentialService(
        DevKeyProvider(key=Fernet.generate_key().decode("ascii")),
        audit_sink=NullAuditSink(),
    )
    requester = Requester(kind="test", id="casa")
    secret = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
    sealed = service.seal_user_totp_secret("user-1", secret)
    assert sealed.startswith("enc:v1:dev_fernet:dev:v1:") and secret not in sealed
    assert len(sealed) <= 255  # User.totp_secret is String(255)
    assert service.open_user_totp_secret("user-1", sealed, requester=requester, reason="t") == secret
    # A ciphertext copied onto another user's row does not open.
    with pytest.raises(CredentialDecryptError):
        service.open_user_totp_secret("user-2", sealed, requester=requester, reason="t")
    assert service.open_user_totp_secret("user-1", secret, requester=requester, reason="t") == secret


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("secret", "provider", "answer"),
    [
        ("", "hcaptcha", {"success": True}),          # enabled without a secret
        ("s3cret", "unknown", {"success": True}),     # unknown provider
        ("s3cret", "hcaptcha", ConnectionError()),    # provider unreachable
        ("s3cret", "hcaptcha", (503, {"success": True})),  # provider error status
        ("s3cret", "hcaptcha", {"success": "yes"}),   # unreadable answer
    ],
    ids=["missing-secret", "unknown-provider", "provider-down", "provider-error", "malformed"],
)
async def test_enabled_captcha_fails_closed(monkeypatch, secret, provider, answer):
    from packages.core.services import captcha_service

    class _Response:
        def __init__(self, status, payload):
            self.status_code, self._payload = status, payload

        def json(self):
            return self._payload

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            if isinstance(answer, Exception):
                raise answer
            status, payload = answer if isinstance(answer, tuple) else (200, answer)
            return _Response(status, payload)

    monkeypatch.setattr(captcha_service, "CAPTCHA_ENABLED", True)
    monkeypatch.setattr(captcha_service, "CAPTCHA_SECRET", secret)
    monkeypatch.setattr(captcha_service, "CAPTCHA_PROVIDER", provider)
    monkeypatch.setattr(captcha_service.httpx, "AsyncClient", _Client)
    assert await captcha_service.verify_captcha("token") is False

    # The same setup with a confirmed answer passes, so the cases above fail for their reason.
    answer = {"success": True}
    monkeypatch.setattr(captcha_service, "CAPTCHA_SECRET", "s3cret")
    monkeypatch.setattr(captcha_service, "CAPTCHA_PROVIDER", "hcaptcha")
    assert await captcha_service.verify_captcha("token") is True


@pytest.mark.asyncio
async def test_login_rate_limit_uses_account_failure_budget(monkeypatch):
    monkeypatch.setenv("AUTH_RATE_LIMIT_ENABLED", "true")
    monkeypatch.setattr(auth_rate_limit, "_ACCOUNT_LIMIT", 2)
    auth_rate_limit._MEMORY_BUCKETS.clear()

    async def no_redis(*_args, **_kwargs):
        return None

    monkeypatch.setattr(auth_rate_limit, "_redis_check", no_redis)
    monkeypatch.setattr(auth_rate_limit, "_redis_increment", no_redis)
    assert (await auth_rate_limit.record_login_failure("user@example.com", "192.0.2.1")).allowed
    assert (await auth_rate_limit.record_login_failure("user@example.com", "192.0.2.1")).allowed
    decision = await auth_rate_limit.check_login_allowed("user@example.com", "192.0.2.1")
    assert not decision.allowed
    assert decision.retry_after > 0


@pytest.mark.asyncio
async def test_login_rate_limit_redis_increment_keeps_ttl_after_lost_reply(monkeypatch):
    from packages.core import cache

    class LostReplyRedis:
        def __init__(self):
            self.values: dict[str, int] = {}
            self.expires: dict[str, int] = {}
            self.lose_reply = True

        async def eval(self, _script: str, key_count: int, key: str, seconds: int):
            assert key_count == 1
            if "INCR" in _script:
                self.values[key] = self.values.get(key, 0) + 1
            if self.expires.get(key, -1) < 0:
                self.expires[key] = int(seconds)
            if self.lose_reply and "INCR" in _script:
                self.lose_reply = False
                raise RuntimeError("connection lost after script execution")
            return [self.values.get(key, 0), self.expires.get(key, -2)]

        async def get(self, key: str):
            return self.values.get(key)

        async def ttl(self, key: str) -> int:
            return self.expires.get(key, -1)

    redis = LostReplyRedis()

    async def get_redis():
        return redis

    monkeypatch.setattr(cache, "_get_redis", get_redis)

    first = await auth_rate_limit._redis_increment("account:test", limit=2, window=60)
    second = await auth_rate_limit._redis_increment("account:test", limit=2, window=60)
    decision = await auth_rate_limit._redis_check("account:test", limit=2, window=60)

    assert first is None
    assert second is not None and second.allowed
    assert decision is not None and not decision.allowed
    assert decision.retry_after == 60
    assert redis.expires == {"auth:fail:account:test": 60}


@pytest.mark.asyncio
async def test_login_rate_limit_repairs_existing_counter_without_ttl(monkeypatch):
    from packages.core import cache

    class OrphanRedis:
        def __init__(self):
            self.values = {"auth:fail:account:locked": 2}
            self.expires: dict[str, int] = {}

        async def eval(self, _script: str, key_count: int, key: str, seconds: int):
            assert key_count == 1
            count = self.values.get(key, 0)
            if count and self.expires.get(key, -1) < 0:
                self.expires[key] = int(seconds)
            return [count, self.expires.get(key, -2)]

    redis = OrphanRedis()

    async def get_redis():
        return redis

    monkeypatch.setattr(cache, "_get_redis", get_redis)

    decision = await auth_rate_limit._redis_check("account:locked", limit=2, window=60)

    assert decision is not None and not decision.allowed
    assert decision.retry_after == 60
    assert redis.expires == {"auth:fail:account:locked": 60}


def test_login_rate_limit_fallback_has_bounded_cardinality(monkeypatch):
    auth_rate_limit._MEMORY_BUCKETS.clear()
    monkeypatch.setattr(auth_rate_limit, "_MEMORY_MAX_BUCKETS", 3)
    monkeypatch.setattr(auth_rate_limit, "_MEMORY_LAST_CLEANUP", 0.0)
    for index in range(10):
        auth_rate_limit._memory_increment(
            f"account:{index}",
            limit=10,
            window=900,
        )
    assert len(auth_rate_limit._MEMORY_BUCKETS) == 3
    assert list(auth_rate_limit._MEMORY_BUCKETS) == [
        "account:7",
        "account:8",
        "account:9",
    ]


@pytest.mark.asyncio
async def test_code_monitor_never_executes_on_the_api_host(monkeypatch):
    from packages.core.ai.tools import code_tool

    def forbidden(*_args, **_kwargs):
        raise AssertionError("host subprocess execution must not be reachable")

    monkeypatch.setattr(code_tool.subprocess, "Popen", forbidden)
    response = json.loads(await code_tool._handle_monitor_start({"command": "id"}, "entity-1"))
    assert "unavailable on the API host" in response["error"]


