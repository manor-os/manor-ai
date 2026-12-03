"""HashiCorp Vault Transit-engine KeyProvider.

Why Transit:
  * AES-256-GCM with derived keys — context-bound, so a ciphertext from
    one (entity, integration) row cannot be replayed into another row.
  * Native key rotation: rewrap leaves old refs valid until they're
    re-encrypted, so credential migrations don't need a downtime window.
  * Plaintext never touches Vault storage — only the wrapped DEK does.

Operational notes:
  * In dev (docker-compose) Vault runs in ``-dev`` mode: in-memory,
    auto-unsealed, single root token. Fine for local/CI; **not** for
    production.
  * In production, run Vault in server mode with auto-unseal (cloud KMS
    or Shamir) and an AppRole / token-renewable identity for Manor.
  * The transit key is created on first use with derived=True. Existing
    deployments without derived keys will fail decrypt — by design — and
    must be migrated.

How a Vault failure is reported:
  * Only a 400 from Vault (hvac ``InvalidRequest``) is about the ciphertext.
    Transit answers 400 for a wrong context, a tampered or malformed
    ciphertext, a key version below ``min_decryption_version`` and a key that
    no longer exists. That ciphertext will never open:
    ``CredentialDecryptError``.
  * Everything else says nothing about the data and becomes
    ``CredentialProviderUnavailable``: an unreachable Vault, 503 (sealed or
    standby), other 5xx, 429 (rate limited), 412/473 (standby consistency),
    404 (the transit mount is not there) and 401/403. Vault answers 403
    "permission denied" for an expired, revoked or unknown token and for a
    policy that does not allow the call; both are Manor's own Vault identity
    and an operator fixes them. Asking the owner to reconnect would not help,
    since storing the new credential needs the same identity.
"""
from __future__ import annotations

import base64
import binascii
import functools
import hashlib
import json
import logging
from typing import Optional

from packages.core.credentials.audit import AuditEvent, AuditSink, NullAuditSink
from packages.core.credentials.base import (
    CredentialError,
    CredentialDecryptError,
    CredentialNotFound,
    CredentialProviderUnavailable,
    HealthResult,
    KeyProvider,
    Requester,
)

logger = logging.getLogger(__name__)


def _is_transport_error(exc: BaseException) -> bool:
    try:
        from requests.exceptions import RequestException
    except ImportError:  # pragma: no cover - hvac always brings requests
        return False
    return isinstance(exc, RequestException)


def _vault_reachable(method):
    """Report an unreachable Vault as ``CredentialProviderUnavailable``.

    hvac raises the HTTP library's own exceptions when Vault cannot be
    reached. They escape callers that handle CredentialError and carry the
    internal Vault address, so map them here. This is not a decrypt error:
    the credential itself may be fine.
    """

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except Exception as exc:
            if not _is_transport_error(exc):
                raise
            logger.warning("Vault request failed (%s)", type(exc).__name__)
            raise CredentialProviderUnavailable("vault is unavailable") from None

    return wrapper


def _rejects_the_request(exc: BaseException) -> bool:
    """True for a Vault answer about what was sent (400), not about Vault itself."""

    from hvac.exceptions import InvalidRequest, ParamValidationError

    return isinstance(exc, (InvalidRequest, ParamValidationError))


def _unavailable(exc: BaseException, what: str = "vault is unavailable") -> CredentialProviderUnavailable:
    """The typed outage for a Vault answer; its text keeps Vault's address out."""

    logger.warning("Vault could not serve the request: %s (%s)", what, type(exc).__name__)
    return CredentialProviderUnavailable(f"{what} ({type(exc).__name__})")


def _ctx_b64(context: dict[str, str]) -> str:
    """Canonical, deterministic JSON encoding of the context dict.

    Vault's derived-key feature requires the same context bytes for both
    encrypt and decrypt — sorting keys + compact separators avoids any
    ambiguity from Python dict iteration order.
    """
    canonical = json.dumps(context, sort_keys=True, separators=(",", ":"))
    return base64.b64encode(canonical.encode("utf-8")).decode("ascii")


class VaultKeyProvider:
    backend = "vault_transit"

    def __init__(
        self,
        addr: str,
        token: str,
        *,
        transit_key: str = "manor-keys",
        audit_sink: Optional[AuditSink] = None,
        mount_point: str = "transit",
        allow_bootstrap: bool = True,
    ):
        if not addr:
            raise ValueError("VaultKeyProvider requires VAULT_ADDR")
        if not token:
            raise ValueError("VaultKeyProvider requires VAULT_TOKEN")

        # Lazy-import hvac so dev/test environments without it can still
        # import this module via the credentials factory; only Vault-
        # backed deployments actually need the dependency.
        try:
            import hvac as _hvac  # noqa: F401
            from hvac.exceptions import (  # noqa: F401
                InvalidPath, InvalidRequest, VaultError,
            )
        except ImportError as exc:  # noqa: BLE001
            raise RuntimeError(
                "hvac is required for VaultKeyProvider. "
                "Install with `pip install hvac`, or set "
                "CREDENTIAL_BACKEND=dev to use the in-process provider."
            ) from exc
        self._hvac_module = _hvac
        self._hvac_exceptions = {
            "InvalidPath": InvalidPath,
            "InvalidRequest": InvalidRequest,
            "VaultError": VaultError,
        }

        self._client = _hvac.Client(url=addr, token=token)
        self._key = transit_key
        self._mount = mount_point
        self._audit = audit_sink or NullAuditSink()
        self._allow_bootstrap = allow_bootstrap
        self._key_ensured = False

    # ── Setup ──

    @_vault_reachable
    def _ensure_transit_key(self) -> None:
        if self._key_ensured:
            return
        try:
            # Production runtime tokens should only need transit access. Avoid
            # sys/mounts unless the key is missing and we're bootstrapping a
            # local/dev Vault.
            self._client.secrets.transit.read_key(
                name=self._key, mount_point=self._mount,
            )
            self._key_ensured = True
            return
        except self._hvac_exceptions["InvalidPath"]:
            if not self._allow_bootstrap:
                # A deployment fault: nothing can be stored or opened until
                # an operator restores the key, so it is not one row's data.
                raise CredentialProviderUnavailable(
                    "vault transit key is unavailable and bootstrap is disabled"
                ) from None
        except self._hvac_exceptions["VaultError"] as exc:
            # None of these is about a ciphertext: no ciphertext was sent.
            raise _unavailable(exc, "vault transit key check failed") from None

        # The transit secret engine itself must be enabled. In dev mode we
        # enable it on demand; in production this belongs to deploy-time Vault
        # bootstrap and should not be reached for a healthy runtime token.
        try:
            self._client.sys.enable_secrets_engine(
                backend_type="transit", path=self._mount,
            )
        except self._hvac_exceptions["InvalidRequest"]:
            # Already mounted — fine.
            pass
        except self._hvac_exceptions["VaultError"] as exc:
            raise _unavailable(exc, "vault transit mount unavailable") from None

        try:
            self._client.secrets.transit.read_key(
                name=self._key, mount_point=self._mount,
            )
        except self._hvac_exceptions["InvalidPath"]:
            try:
                self._client.secrets.transit.create_key(
                    name=self._key,
                    key_type="aes256-gcm96",
                    derived=True,
                    exportable=False,
                    mount_point=self._mount,
                )
            except self._hvac_exceptions["VaultError"] as exc:
                raise _unavailable(exc, "vault transit key create failed") from None
        except self._hvac_exceptions["VaultError"] as exc:
            raise _unavailable(exc, "vault transit key check failed") from None
        self._key_ensured = True

    # ── KeyProvider API ──

    def cluster_id(self) -> str:
        """Return a stable Vault identity without exposing secrets.

        Vault's file storage does not always expose ``cluster_id`` through
        ``/sys/health``. The Transit key's first-version creation time is
        immutable for that Vault/key pair and readable by the runtime token,
        so it is a suitable non-secret fallback for migration safety checks.
        """
        try:
            status = self._client.sys.read_health_status(method="GET")
            if hasattr(status, "json"):
                status = status.json()
            if isinstance(status, dict):
                cluster_id = status.get("cluster_id")
                if isinstance(cluster_id, str) and cluster_id.strip():
                    return cluster_id.strip()
        except Exception:  # noqa: BLE001
            pass

        try:
            response = self._client.secrets.transit.read_key(
                name=self._key,
                mount_point=self._mount,
            )
            data = response.get("data") if isinstance(response, dict) else None
            keys = data.get("keys") if isinstance(data, dict) else None
            first_version = keys.get("1") if isinstance(keys, dict) else None
            creation_time = first_version.get("creation_time") if isinstance(first_version, dict) else None
            if not isinstance(creation_time, str) or not creation_time.strip():
                raise CredentialError("vault cluster identity is unavailable")
            identity = json.dumps(
                {
                    "creation_time": creation_time,
                    "mount_point": self._mount,
                    "name": self._key,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            return f"transit-key:{hashlib.sha256(identity.encode('utf-8')).hexdigest()}"
        except CredentialError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise CredentialError("vault cluster identity is unavailable") from exc

    @_vault_reachable
    def encrypt(self, plaintext: bytes, context: dict[str, str]) -> str:
        self._ensure_transit_key()
        if not plaintext:
            # Empty round-trip — store an empty ciphertext sentinel so
            # the decrypt path can short-circuit without calling Vault.
            return "vault:empty:"
        try:
            resp = self._client.secrets.transit.encrypt_data(
                name=self._key,
                plaintext=base64.b64encode(plaintext).decode("ascii"),
                context=_ctx_b64(context),
                mount_point=self._mount,
            )
        except self._hvac_exceptions["VaultError"] as exc:
            if not _rejects_the_request(exc):
                raise _unavailable(exc, "vault transit encrypt failed") from None
            raise CredentialError("vault transit encrypt failed") from None
        ref = resp["data"]["ciphertext"]
        self._audit.log(AuditEvent(
            credential_ref=ref,
            action="encrypt",
            requester_kind=None,
            requester_id=None,
            step_id=None,
            reason=None,
        ))
        return ref

    @_vault_reachable
    def decrypt(
        self,
        ref: str,
        context: dict[str, str],
        *,
        reason: str,
        requester: Requester,
    ) -> bytes:
        if not ref:
            raise CredentialNotFound("empty credential ref")

        self._audit.log(AuditEvent(
            credential_ref=ref,
            action="decrypt",
            requester_kind=requester.kind,
            requester_id=requester.id,
            step_id=requester.step_id,
            reason=reason,
        ))

        if ref == "vault:empty:":
            return b""

        self._ensure_transit_key()
        try:
            resp = self._client.secrets.transit.decrypt_data(
                name=self._key,
                ciphertext=ref,
                context=_ctx_b64(context),
                mount_point=self._mount,
            )
        except self._hvac_exceptions["VaultError"] as exc:
            # Provider diagnostics may contain submitted material. Keep the
            # public failure typed and generic instead of returning that text.
            if not _rejects_the_request(exc):
                raise _unavailable(exc) from None
            raise CredentialDecryptError("vault transit decryption failed") from None
        try:
            plaintext = resp["data"]["plaintext"]
            if not isinstance(plaintext, str):
                raise ValueError("plaintext must be a base64 string")
            return base64.b64decode(plaintext, validate=True)
        except (KeyError, TypeError, ValueError, binascii.Error):
            raise CredentialDecryptError("vault returned an invalid decryption response") from None

    @_vault_reachable
    def rotate(self) -> None:
        self._ensure_transit_key()
        try:
            self._client.secrets.transit.rotate_key(
                name=self._key, mount_point=self._mount,
            )
        except self._hvac_exceptions["VaultError"] as exc:
            if not _rejects_the_request(exc):
                raise _unavailable(exc, "vault transit rotate failed") from None
            raise CredentialError("vault transit rotate failed") from None
        self._audit.log(AuditEvent(
            credential_ref=None,
            action="rotate",
            requester_kind="system",
            requester_id="vault_provider",
            step_id=None,
            reason="manual_rotate",
        ))

    def health(self) -> HealthResult:
        try:
            is_authenticated = getattr(self._client, "is_authenticated", None)
            if callable(is_authenticated) and not is_authenticated():
                return HealthResult(ok=False, detail="vault token is invalid or unauthorized")
            sealed = self._client.sys.is_sealed()
            if sealed:
                return HealthResult(ok=False, detail="vault is sealed")
            try:
                # Dev Vault is intentionally in-memory, so its Transit mount
                # and key disappear whenever the container restarts. Use the
                # same idempotent bootstrap as encrypt/decrypt before probing
                # the key. A restricted production token still fails clearly
                # if deploy-time bootstrap was omitted.
                self._ensure_transit_key()
            except CredentialError as exc:
                return HealthResult(ok=False, detail=str(exc))
            try:
                self._client.secrets.transit.encrypt_data(
                    name=self._key,
                    plaintext=base64.b64encode(b"health").decode("ascii"),
                    context=_ctx_b64({"purpose": "credential_health"}),
                    mount_point=self._mount,
                )
            except self._hvac_exceptions["VaultError"] as exc:
                return HealthResult(ok=False, detail=f"vault transit encrypt failed: {exc}")
            return HealthResult(ok=True, detail=f"key={self._key}")
        except Exception as exc:  # noqa: BLE001
            return HealthResult(ok=False, detail=str(exc))

    # Re-export for the assertion in CredentialService — runtime-checkable
    # Protocol matches duck-typed attributes already, but mypy is happier
    # with an explicit cast.
    if False:  # pragma: no cover — type-check assist only
        _: KeyProvider = None  # type: ignore[assignment]
