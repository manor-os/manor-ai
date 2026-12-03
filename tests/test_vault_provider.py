from __future__ import annotations

from types import SimpleNamespace

import pytest

from packages.core.credentials import CredentialDecryptError, Requester
from packages.core.credentials.vault_provider import VaultKeyProvider


class _FakeTransit:
    def __init__(self) -> None:
        self.read_calls = 0
        self.encrypt_calls = 0

    def read_key(self, *, name: str, mount_point: str):
        self.read_calls += 1
        return {"data": {"name": name, "mount_point": mount_point}}

    def encrypt_data(self, **_kwargs):
        self.encrypt_calls += 1
        return {"data": {"ciphertext": "vault:v1:health"}}


class _FakeSys:
    def __init__(self) -> None:
        self.enable_calls = 0

    def enable_secrets_engine(self, **_kwargs):
        self.enable_calls += 1
        raise AssertionError("health/ensure must not require sys/mounts for an existing transit key")

    def is_sealed(self) -> bool:
        return False


class _FakeClient:
    def __init__(self, *, authenticated: bool) -> None:
        self._authenticated = authenticated
        self.sys = _FakeSys()
        self.secrets = SimpleNamespace(transit=_FakeTransit())

    def is_authenticated(self) -> bool:
        return self._authenticated


def _provider_with_client(client: _FakeClient) -> VaultKeyProvider:
    provider = VaultKeyProvider("http://vault:8200", "token", transit_key="manor-keys")
    provider._client = client  # noqa: SLF001
    return provider


def test_ensure_transit_key_reads_existing_key_without_sys_mount_permission() -> None:
    client = _FakeClient(authenticated=True)
    provider = _provider_with_client(client)

    provider._ensure_transit_key()  # noqa: SLF001

    assert client.secrets.transit.read_calls == 1
    assert client.sys.enable_calls == 0


def test_health_reports_invalid_vault_token() -> None:
    provider = _provider_with_client(_FakeClient(authenticated=False))

    health = provider.health()

    assert health.ok is False
    assert "token" in health.detail.lower()


def test_health_ensures_transit_key_before_encrypt_probe() -> None:
    client = _FakeClient(authenticated=True)
    provider = _provider_with_client(client)

    health = provider.health()

    assert health.ok is True
    assert client.secrets.transit.read_calls == 1
    assert client.secrets.transit.encrypt_calls == 1
    assert client.sys.enable_calls == 0


@pytest.mark.parametrize("response", [{"data": {"plaintext": "%%%"}}, {"data": {"plaintext": None}}, {"data": {}}, None])
def test_decrypt_rejects_malformed_vault_response(monkeypatch, response) -> None:
    client = _FakeClient(authenticated=True)
    monkeypatch.setattr(client.secrets.transit, "decrypt_data", lambda **_kwargs: response, raising=False)
    provider = _provider_with_client(client)
    with pytest.raises(CredentialDecryptError, match="invalid decryption response"):
        provider.decrypt("vault:v1:test-only", {"entity_id": "fixture"}, reason="test", requester=Requester(kind="test", id="test"))


def test_decrypt_does_not_expose_vault_error_material(monkeypatch) -> None:
    from hvac.exceptions import InvalidRequest

    client = _FakeClient(authenticated=True)
    def fail(**_kwargs):
        raise InvalidRequest("submitted ciphertext TEST_ONLY_PROVIDER_MATERIAL")
    monkeypatch.setattr(client.secrets.transit, "decrypt_data", fail, raising=False)
    provider = _provider_with_client(client)
    with pytest.raises(CredentialDecryptError) as raised:
        provider.decrypt("vault:v1:test-only", {"entity_id": "fixture"}, reason="test", requester=Requester(kind="test", id="test"))
    assert str(raised.value) == "vault transit decryption failed"
    assert "TEST_ONLY_PROVIDER_MATERIAL" not in str(raised.value)


def _vault_answers(status: int):
    from hvac.exceptions import VaultError

    def answer(**_kwargs):
        # hvac's own status mapping, as its adapter raises it for a response.
        raise VaultError.from_status(status, f"status {status}", method="POST", url="http://vault.internal:8200/v1/x")

    return answer


# 400 is Transit's answer about the ciphertext (wrong context, tampered, key
# version too old, key gone). Everything else is Vault or Manor's identity:
# 401/403 token or policy, 404 mount missing, 412 standby consistency,
# 429 rate limited, 5xx including 503 sealed.
@pytest.mark.parametrize(
    ("status", "outage"),
    [(400, False), (401, True), (403, True), (404, True), (412, True), (429, True),
     (500, True), (502, True), (503, True)],
)
def test_decrypt_tells_an_outage_from_a_ciphertext_that_never_opens(monkeypatch, status, outage) -> None:
    from packages.core.credentials import CredentialProviderUnavailable

    client = _FakeClient(authenticated=True)
    monkeypatch.setattr(client.secrets.transit, "decrypt_data", _vault_answers(status), raising=False)
    provider = _provider_with_client(client)
    expected = CredentialProviderUnavailable if outage else CredentialDecryptError
    with pytest.raises(expected) as raised:
        provider.decrypt("vault:v1:test-only", {"entity_id": "fixture"}, reason="test", requester=Requester(kind="test", id="test"))
    assert isinstance(raised.value, CredentialDecryptError) is not outage
    assert "vault.internal" not in str(raised.value)


def test_a_sealed_vault_during_the_key_check_is_an_outage(monkeypatch) -> None:
    from packages.core.credentials import CredentialProviderUnavailable

    client = _FakeClient(authenticated=True)
    monkeypatch.setattr(client.secrets.transit, "read_key", _vault_answers(503))
    provider = _provider_with_client(client)
    with pytest.raises(CredentialProviderUnavailable):
        provider.decrypt("vault:v1:test-only", {"entity_id": "fixture"}, reason="test", requester=Requester(kind="test", id="test"))
    with pytest.raises(CredentialProviderUnavailable):
        provider.encrypt(b"secret", {"entity_id": "fixture"})


def test_decrypt_decodes_valid_vault_response(monkeypatch) -> None:
    client = _FakeClient(authenticated=True)
    monkeypatch.setattr(client.secrets.transit, "decrypt_data", lambda **_kwargs: {"data": {"plaintext": "Zml4dHVyZQ=="}}, raising=False)
    provider = _provider_with_client(client)
    assert provider.decrypt(
        "vault:v1:test-only", {"entity_id": "fixture"}, reason="test", requester=Requester(kind="test", id="test")
    ) == b"fixture"


def _closed_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.parametrize("operation", ["encrypt", "decrypt", "rotate"])
def test_unreachable_vault_is_an_outage(operation) -> None:
    from packages.core.credentials import CredentialProviderUnavailable

    address = f"http://127.0.0.1:{_closed_port()}"
    provider = VaultKeyProvider(address, "token", allow_bootstrap=False)
    calls = {
        "encrypt": lambda: provider.encrypt(b"secret", {"entity_id": "fixture"}),
        "decrypt": lambda: provider.decrypt(
            "vault:v1:test-only", {"entity_id": "fixture"}, reason="test", requester=Requester(kind="test", id="test"),
        ),
        "rotate": provider.rotate,
    }
    with pytest.raises(CredentialProviderUnavailable) as raised:
        calls[operation]()
    # An outage is not a bad credential, and the Vault address stays internal.
    assert not isinstance(raised.value, CredentialDecryptError)
    assert str(raised.value) == "vault is unavailable"
    assert address not in str(raised.value)
