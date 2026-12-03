"""High-level credential entry point.

Callers should not interact with KeyProvider directly. Instead:

    from packages.core.credentials import get_credential_service, Requester

    creds_svc = get_credential_service()
    plaintext = creds_svc.lease_integration(
        integration,
        requester=Requester(kind="step", id=step.id, step_id=step.id),
        reason="action:gmail.send_email",
    )

The service handles three storage schemes transparently:

  legacy_jsonb  — historical rows whose ``credentials`` JSONB column
                  holds the plaintext. Returned as-is. Audit event still
                  logged so the operator can see who's still on the old
                  scheme.

  vault_transit — primary. Decrypts via the configured KeyProvider.

  dev_fernet    — local development. Same flow as vault_transit.

New writes always upgrade to the configured KeyProvider's scheme — the
``store_*`` helpers encrypt + clear the JSONB + set ``credential_ref`` +
``credential_scheme`` atomically. Legacy reads continue to work until a
backfill job rewrites them.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

from packages.core.credentials.audit import AuditEvent, AuditSink, NullAuditSink
from packages.core.credentials.base import (
    CredentialError,
    CredentialDecryptError,
    CredentialNotFound,
    HealthResult,
    KeyProvider,
    Requester,
)

if TYPE_CHECKING:
    from packages.core.models.channel import ChannelConfig
    from packages.core.models.document import Integration
    from packages.core.models.integration_session import IntegrationSession
    from packages.core.models.mcp import MCPServer
    from packages.core.models.model_provider import PlatformModelProviderKey
    from packages.core.models.user import OAuthAccount

logger = logging.getLogger(__name__)

_MCP_SERVER_CONTEXT_VERSION = "mcp_server_key_v1"
_MCP_SERVER_LEGACY_CONTEXT_VERSION = "mcp_server_id_v1"
_MCP_SERVER_CONTEXT_CONFIG_KEY = "_credential_context"


@dataclass
class _StoredCreds:
    ref: Optional[str]
    scheme: str
    legacy_plaintext: Optional[dict]


class CredentialService:
    def __init__(
        self,
        key_provider: KeyProvider,
        *,
        audit_sink: Optional[AuditSink] = None,
    ):
        self._kp = key_provider
        self._audit = audit_sink or NullAuditSink()

    @property
    def backend(self) -> str:
        return self._kp.backend

    def health(self) -> HealthResult:
        """Return the configured key provider's readiness state."""
        return self._kp.health()

    def seal_google_continuation(self, user_id: str, data: dict) -> str:
        """Keep provider credentials out of the plaintext MFA challenge in Redis."""
        return self._kp.encrypt(json.dumps(data).encode(), {"kind": "google_signin", "user_id": user_id})

    def open_google_continuation(self, user_id: str, ref: str) -> dict:
        return self._lease(
            scheme=self._kp.backend, ref=ref, legacy_plaintext=None,
            context={"kind": "google_signin", "user_id": user_id},
            requester=Requester(kind="user", id=user_id), reason="google_signin.complete_mfa",
        )

    # ── Integration ──

    def lease_integration(
        self,
        integration: "Integration",
        *,
        requester: Requester,
        reason: str,
    ) -> dict:
        """Return the plaintext credential dict for an Integration row.

        Routes by ``credential_scheme``. For legacy rows, the JSONB
        ``credentials`` column is returned directly (no decrypt) but an
        audit event still fires so we can track the migration tail.
        """
        scheme = (integration.credential_scheme or "legacy_jsonb").lower()
        context = self._integration_context(integration)
        return self._lease(
            scheme=scheme,
            ref=integration.credential_ref,
            legacy_plaintext=integration.credentials,
            context=context,
            requester=requester,
            reason=reason,
        )

    def store_integration(
        self,
        integration: "Integration",
        plaintext: dict,
    ) -> None:
        """Encrypt + persist on the Integration row in place. Caller is
        responsible for committing the surrounding transaction.

        Mutates: ``credential_ref``, ``credential_scheme``, and clears
        ``credentials`` JSONB to prevent legacy-and-encrypted divergence.
        """
        context = self._integration_context(integration)
        ref = self._kp.encrypt(json.dumps(plaintext).encode("utf-8"), context)
        integration.credential_ref = ref
        integration.credential_scheme = self._kp.backend
        integration.credentials = {}

    # ── OAuthAccount (personal provider tokens) ──

    def lease_oauth_account(
        self,
        account: "OAuthAccount",
        *,
        requester: Requester,
        reason: str,
    ) -> dict:
        scheme = (account.credential_scheme or "legacy_columns").lower()
        legacy = {
            "access_token": account.access_token,
            "refresh_token": account.refresh_token,
        }
        return self._lease(
            scheme="legacy_jsonb" if scheme == "legacy_columns" else scheme,
            ref=account.credential_ref,
            legacy_plaintext={key: value for key, value in legacy.items() if value},
            context=self._oauth_account_context(account),
            requester=requester,
            reason=reason,
        )

    def store_oauth_account(
        self,
        account: "OAuthAccount",
        plaintext: dict,
    ) -> None:
        """Encrypt provider tokens and clear the legacy plaintext columns."""
        ref = self._kp.encrypt(
            json.dumps(plaintext).encode("utf-8"),
            self._oauth_account_context(account),
        )
        account.credential_ref = ref
        account.credential_scheme = self._kp.backend
        account.access_token = None
        account.refresh_token = None

    # ── ChannelConfig ──

    def lease_channel_config(
        self,
        cc: "ChannelConfig",
        *,
        requester: Requester,
        reason: str,
    ) -> dict:
        scheme = (cc.credential_scheme or "legacy_jsonb").lower()
        context = self._channel_context(cc)
        return self._lease(
            scheme=scheme,
            ref=cc.credential_ref,
            legacy_plaintext=cc.credentials,
            context=context,
            requester=requester,
            reason=reason,
        )

    def store_channel_config(
        self,
        cc: "ChannelConfig",
        plaintext: dict,
    ) -> None:
        context = self._channel_context(cc)
        ref = self._kp.encrypt(json.dumps(plaintext).encode("utf-8"), context)
        cc.credential_ref = ref
        cc.credential_scheme = self._kp.backend
        cc.credentials = {}

    # ── ChannelConfig inbound secret ──
    #
    # A Manor-generated secret that an external sender uses to sign
    # callbacks for one ChannelConfig. It is separate from the provider
    # credentials: source-linked configs keep no credential copy of their
    # own, and editing the source connection must not rotate the secret
    # already configured in the sender. Only the encrypted ref is stored,
    # under ChannelConfig.config, so the routing row never holds plaintext.

    @staticmethod
    def _channel_inbound_secret_context(cc: "ChannelConfig") -> dict[str, str]:
        return {
            "kind": "channel_inbound_secret_v1",
            "entity_id": str(cc.entity_id or ""),
            "channel_config_id": str(cc.id or ""),
        }

    def store_channel_inbound_secret(self, cc: "ChannelConfig", secret: str) -> None:
        if not secret:
            raise ValueError("inbound secret is required")
        ref = self._kp.encrypt(
            json.dumps({"secret": secret}).encode("utf-8"),
            self._channel_inbound_secret_context(cc),
        )
        cc.config = {
            **(cc.config or {}),
            "inbound_secret_ref": ref,
            "inbound_secret_scheme": self._kp.backend,
        }

    def lease_channel_inbound_secret(
        self,
        cc: "ChannelConfig",
        *,
        requester: Requester,
        reason: str,
    ) -> Optional[str]:
        """Return the inbound secret, or None when none was ever stored."""
        config = cc.config or {}
        ref = config.get("inbound_secret_ref")
        if not ref:
            return None
        plaintext = self._lease(
            scheme=str(config.get("inbound_secret_scheme") or self._kp.backend).lower(),
            ref=ref,
            legacy_plaintext=None,
            context=self._channel_inbound_secret_context(cc),
            requester=requester,
            reason=reason,
        )
        return str(plaintext.get("secret") or "") or None

    # ── Resident Webchat (never a management credential) ──

    @staticmethod
    def _webchat_resident_context(row) -> dict[str, str]:
        return {"kind": "webchat_resident_v1", "id": row.id,
                "entity_id": row.entity_id, "channel_id": row.channel_config_id,
                "contact_id": row.channel_contact_id, "conversation_id": row.conversation_id,
                "issuer": row.issuer}

    @staticmethod
    def _resident_create_context(row):
        return {"kind": "webchat_resident_create_v1", "id": row.id,
                "binding_id": row.binding_id, "issuer": row.issuer}

    def store_resident_create(self, row, plaintext: dict) -> None:
        row.credential_ref = self._kp.encrypt(
            json.dumps(plaintext).encode("utf-8"), self._resident_create_context(row),
        )
        row.credential_scheme = self._kp.backend

    def lease_resident_create(self, row, *, requester: Requester, reason: str) -> dict:
        return self._lease(scheme=row.credential_scheme, ref=row.credential_ref,
            legacy_plaintext=None, context=self._resident_create_context(row),
            requester=requester, reason=reason)

    def store_webchat_resident(self, row, plaintext: dict) -> None:
        row.credential_ref = self._kp.encrypt(
            json.dumps(plaintext).encode("utf-8"), self._webchat_resident_context(row),
        )
        row.credential_scheme = self._kp.backend

    def lease_webchat_resident(self, row, *, requester: Requester, reason: str) -> dict:
        return self._lease(
            scheme=row.credential_scheme, ref=row.credential_ref,
            legacy_plaintext=None, context=self._webchat_resident_context(row),
            requester=requester, reason=reason,
        )

    # ── A Workspace server's environment (WorkspaceServer: names listed, values here) ──

    @staticmethod
    def _server_env_context(row) -> dict[str, str]:
        return {"kind": "workspace_server_env_v1", "id": row.id, "workspace_id": row.workspace_id}

    def store_server_env(self, row, plaintext: dict) -> None:
        row.credential_ref = self._kp.encrypt(json.dumps(plaintext).encode("utf-8"), self._server_env_context(row))
        row.credential_scheme = self._kp.backend

    def lease_server_env(self, row, *, requester: Requester, reason: str) -> dict:
        if not row.credential_ref:
            return {}
        return self._lease(scheme=row.credential_scheme, ref=row.credential_ref, legacy_plaintext=None,
                           context=self._server_env_context(row), requester=requester, reason=reason)

    # ── Sealed objects in object storage (the data key of one stored object) ──

    @staticmethod
    def _object_key_context(entity_id: str, purpose: str) -> dict[str, str]:
        return {"kind": "object_key_v1", "entity_id": entity_id, "purpose": purpose}

    def wrap_object_key(self, *, entity_id: str, purpose: str, key: bytes) -> tuple[str, str]:
        """``(ref, scheme)`` of one stored object's data key, bound to its entity and purpose."""
        import base64

        payload = json.dumps({"key": base64.b64encode(key).decode("ascii")}).encode("utf-8")
        return self._kp.encrypt(payload, self._object_key_context(entity_id, purpose)), self._kp.backend

    def unwrap_object_key(
        self, *, entity_id: str, purpose: str, ref: str, scheme: str, requester: Requester, reason: str,
    ) -> bytes:
        plaintext = self._lease(
            scheme=scheme, ref=ref, legacy_plaintext=None,
            context=self._object_key_context(entity_id, purpose), requester=requester, reason=reason,
        )
        import base64

        return base64.b64decode(plaintext["key"])


    # ── User TOTP secret (second sign-in factor) ──
    #
    # ``User.totp_secret`` keeps its column: an encrypted value is
    # ``enc:v1:<scheme>:<ref>``. A value without that prefix is a plaintext
    # secret written before encryption; it is read as-is until the backfill
    # (scripts/migrate_totp_secrets.py) or the user's next successful code
    # replaces it. The ciphertext is bound to the user id, so a value copied
    # onto another user's row does not decrypt.

    TOTP_SECRET_PREFIX = "enc:v1:"
    _TOTP_SECRET_MAX_LENGTH = 255  # User.totp_secret is String(255)

    @staticmethod
    def _user_totp_secret_context(user_id: str) -> dict[str, str]:
        return {"kind": "user_totp_secret_v1", "user_id": str(user_id or "")}

    @classmethod
    def totp_secret_is_encrypted(cls, value: Optional[str]) -> bool:
        return bool(value) and str(value).startswith(cls.TOTP_SECRET_PREFIX)

    def seal_user_totp_secret(self, user_id: str, secret: str) -> str:
        """Return the stored form of ``secret`` for ``user_id``. Never plaintext."""
        if not user_id or not secret:
            raise ValueError("user id and TOTP secret are required")
        ref = self._kp.encrypt(
            json.dumps({"secret": secret}).encode("utf-8"),
            self._user_totp_secret_context(user_id),
        )
        value = f"{self.TOTP_SECRET_PREFIX}{self._kp.backend}:{ref}"
        if len(value) > self._TOTP_SECRET_MAX_LENGTH:
            raise CredentialError("encrypted TOTP secret does not fit its column")
        return value

    def open_user_totp_secret(
        self,
        user_id: str,
        stored: Optional[str],
        *,
        requester: Requester,
        reason: str,
    ) -> Optional[str]:
        """Return the plaintext TOTP secret, reading legacy plaintext as-is."""
        if not stored:
            return None
        if not self.totp_secret_is_encrypted(stored):
            return stored
        scheme, separator, ref = stored[len(self.TOTP_SECRET_PREFIX):].partition(":")
        if not separator or not scheme or not ref:
            raise CredentialDecryptError("malformed encrypted TOTP secret")
        plaintext = self._lease(
            scheme=scheme.lower(),
            ref=ref,
            legacy_plaintext=None,
            context=self._user_totp_secret_context(user_id),
            requester=requester,
            reason=reason,
        )
        secret = plaintext.get("secret")
        if not isinstance(secret, str) or not secret:
            raise CredentialDecryptError("encrypted TOTP secret has no value")
        return secret

    # ── IntegrationSession (browser cookies / storage_state) ──

    def lease_browser_session(
        self,
        session: "IntegrationSession",
        *,
        requester: Requester,
        reason: str,
    ) -> dict:
        """Decrypt a captured browser ``storage_state`` JSON blob.

        Returns the Playwright-compatible dict — ``{"cookies": [...],
        "origins": [{"origin": "...", "localStorage": [...]}]}``. Empty
        ``{}`` if the session has no ref yet (still in 'pending' capture).
        """
        scheme = (session.credential_scheme or "vault_transit").lower()
        if not session.session_state_ref:
            # Still in capture; let caller decide whether that's an error.
            return {}
        context = self._session_context(session)
        return self._lease(
            scheme=scheme,
            ref=session.session_state_ref,
            legacy_plaintext=None,
            context=context,
            requester=requester,
            reason=reason,
        )

    def store_browser_session(
        self,
        session: "IntegrationSession",
        storage_state: dict,
    ) -> None:
        """Encrypt + persist a Playwright ``storage_state`` payload on
        the session row in place. Caller commits.

        Mutates: ``session_state_ref``, ``credential_scheme``."""
        context = self._session_context(session)
        ref = self._kp.encrypt(json.dumps(storage_state).encode("utf-8"), context)
        session.session_state_ref = ref
        session.credential_scheme = self._kp.backend

    # ── Convenience: password_pair (username/password tuples) ──
    #
    # Many GUI-only platforms (douyin operator, kuaishou,
    # boss-zhipin, ...) don't expose an OAuth or API-key flow. The
    # operator stores their login as a password_pair Integration, then
    # an approved integration runtime leases it just-in-time to log in,
    # extracts a session, and persists that session under an
    # IntegrationSession (cookie_jar) so subsequent runs reuse cookies.
    #
    # Storage shape (what gets encrypted):
    #     {"username": "...", "password": "...", "two_factor_hint": "..."}

    def store_password_pair(
        self,
        integration: "Integration",
        *,
        username: str,
        password: str,
        two_factor_hint: str | None = None,
    ) -> None:
        if not username or not password:
            raise ValueError("username and password are required")
        payload = {"username": username, "password": password}
        if two_factor_hint:
            payload["two_factor_hint"] = two_factor_hint
        self.store_integration(integration, payload)

    def lease_password_pair(
        self,
        integration: "Integration",
        *,
        requester: Requester,
        reason: str,
    ) -> dict:
        """Decrypt and return the {username, password} pair. Raises if
        the Integration was stored with a different shape."""
        plaintext = self.lease_integration(
            integration, requester=requester, reason=reason,
        )
        if "username" not in plaintext or "password" not in plaintext:
            raise ValueError(
                "Integration credentials are not a password_pair "
                "(missing username/password)."
            )
        return plaintext

    # ── MCPServer (system-level secrets — OAuth client_secret) ──
    #
    # MCPServer rows are global, not per-entity. Used to encrypt the
    # OAuth client_secret (and any future system-level secrets) so
    # Manor's prod DB never holds OAuth credentials in plaintext. The
    # client_id stays in ``default_config`` (it's not secret).

    def lease_mcp_server(
        self,
        server: "MCPServer",
        *,
        requester: Requester,
        reason: str,
    ) -> dict:
        scheme = (server.credential_scheme or "legacy_jsonb").lower()
        # Legacy path: read oauth_client_secret out of default_config
        # so existing rows keep working until they're re-seeded.
        legacy_plaintext = None
        cfg = server.default_config or {}
        if scheme == "legacy_jsonb":
            secret = cfg.get("oauth_client_secret") if isinstance(cfg, dict) else None
            if secret:
                legacy_plaintext = {"oauth_client_secret": secret}
        contexts = self._mcp_server_contexts_for_lease(server)
        return self._lease_with_contexts(
            scheme=scheme,
            ref=server.credential_ref,
            legacy_plaintext=legacy_plaintext,
            contexts=contexts,
            requester=requester,
            reason=reason,
        )

    def store_mcp_server(
        self,
        server: "MCPServer",
        plaintext: dict,
    ) -> None:
        """Encrypt + persist secrets onto the MCPServer row in place.

        Caller commits the surrounding transaction. Mutates
        ``credential_ref`` + ``credential_scheme`` and clears any
        plaintext ``oauth_client_secret`` from ``default_config``.
        """
        context = self._mcp_server_context(server)
        ref = self._kp.encrypt(json.dumps(plaintext).encode("utf-8"), context)
        server.credential_ref = ref
        server.credential_scheme = self._kp.backend
        # Strip plaintext secret from default_config — non-secret keys
        # (oauth_client_id, oauth_scopes, _oauth_source) stay.
        cfg = dict(server.default_config or {})
        cfg.pop("oauth_client_secret", None)
        cfg[_MCP_SERVER_CONTEXT_CONFIG_KEY] = _MCP_SERVER_CONTEXT_VERSION
        server.default_config = cfg

    # ── PlatformModelProviderKey (platform official model tokens) ──

    def lease_model_provider_key(
        self,
        row: "PlatformModelProviderKey",
        *,
        requester: Requester,
        reason: str,
    ) -> dict:
        scheme = (row.credential_scheme or "legacy_jsonb").lower()
        return self._lease(
            scheme=scheme,
            ref=row.credential_ref,
            legacy_plaintext=None,
            context=self._model_provider_key_context(row),
            requester=requester,
            reason=reason,
        )

    def store_model_provider_key(
        self,
        row: "PlatformModelProviderKey",
        plaintext: dict,
    ) -> None:
        context = self._model_provider_key_context(row)
        ref = self._kp.encrypt(json.dumps(plaintext).encode("utf-8"), context)
        row.credential_ref = ref
        row.credential_scheme = self._kp.backend

    # ── Convenience: cookie_jar (alias for browser_session) ──
    #
    # cookie_jar IS the Playwright ``storage_state`` blob. It's a thin
    # alias so the rest of the codebase can refer to "cookie jar" by
    # its conceptual name without callers having to know about the
    # IntegrationSession table.

    def store_cookie_jar(
        self,
        session: "IntegrationSession",
        cookie_jar: dict,
    ) -> None:
        self.store_browser_session(session, cookie_jar)

    def lease_cookie_jar(
        self,
        session: "IntegrationSession",
        *,
        requester: Requester,
        reason: str,
    ) -> dict:
        return self.lease_browser_session(session, requester=requester, reason=reason)

    # ── Internals ──

    @staticmethod
    def _session_context(session: "IntegrationSession") -> dict[str, str]:
        return {
            "kind": "integration_session",
            "entity_id": str(session.entity_id or ""),
            "session_id": str(session.id or ""),
            "provider": str(session.provider or ""),
        }

    @staticmethod
    def _integration_context(integration: "Integration") -> dict[str, str]:
        return {
            "kind": "integration",
            "entity_id": str(integration.entity_id or ""),
            "integration_id": str(integration.id or ""),
            "provider": str(integration.provider or ""),
        }

    @staticmethod
    def _oauth_account_context(account: "OAuthAccount") -> dict[str, str]:
        return {
            "kind": "oauth_account",
            "user_id": str(account.user_id or ""),
            "oauth_account_id": str(account.id or ""),
            "provider": str(account.provider or ""),
        }

    @staticmethod
    def _channel_context(cc: "ChannelConfig") -> dict[str, str]:
        return {
            "kind": "channel_config",
            "entity_id": str(cc.entity_id or ""),
            "channel_config_id": str(cc.id or ""),
            "provider": str(cc.provider or ""),
        }

    @staticmethod
    def _mcp_server_context(server: "MCPServer") -> dict[str, str]:
        return {
            "kind": "mcp_server",
            "server_key": str(server.server_key or ""),
        }

    @staticmethod
    def _model_provider_key_context(row: "PlatformModelProviderKey") -> dict[str, str]:
        return {
            "kind": "platform_model_provider_key",
            "provider": str(row.provider or ""),
        }

    @staticmethod
    def _mcp_server_legacy_context(server: "MCPServer") -> dict[str, str]:
        return {
            "kind": "mcp_server",
            "mcp_server_id": str(server.id or ""),
            "server_key": str(server.server_key or ""),
        }

    @staticmethod
    def _mcp_server_contexts_for_lease(server: "MCPServer") -> list[dict[str, str]]:
        cfg = server.default_config if isinstance(server.default_config, dict) else {}
        context_version = cfg.get(_MCP_SERVER_CONTEXT_CONFIG_KEY)
        stable = CredentialService._mcp_server_context(server)
        legacy = CredentialService._mcp_server_legacy_context(server)

        if context_version == _MCP_SERVER_CONTEXT_VERSION:
            contexts = [stable, legacy]
        elif context_version == _MCP_SERVER_LEGACY_CONTEXT_VERSION:
            contexts = [legacy, stable]
        else:
            # Rows written before the context marker used the database id in
            # the Vault AAD. Keep the first read cheap for healthy existing
            # rows; new key-only writes carry the marker above.
            contexts = [legacy]

        unique: list[dict[str, str]] = []
        for context in contexts:
            if context not in unique:
                unique.append(context)
        return unique

    def _lease_with_contexts(
        self,
        *,
        scheme: str,
        ref: Optional[str],
        legacy_plaintext: Optional[dict],
        contexts: list[dict[str, str]],
        requester: Requester,
        reason: str,
    ) -> dict:
        last_decrypt_error: CredentialDecryptError | None = None
        for context in contexts:
            try:
                return self._lease(
                    scheme=scheme,
                    ref=ref,
                    legacy_plaintext=legacy_plaintext,
                    context=context,
                    requester=requester,
                    reason=reason,
                )
            except CredentialDecryptError as exc:
                last_decrypt_error = exc

        if last_decrypt_error is not None:
            raise last_decrypt_error
        return {}

    def _lease(
        self,
        *,
        scheme: str,
        ref: Optional[str],
        legacy_plaintext: Optional[dict],
        context: dict[str, str],
        requester: Requester,
        reason: str,
    ) -> dict:
        if scheme == "legacy_jsonb":
            self._audit.log(AuditEvent(
                credential_ref=None,
                action="lease_legacy",
                requester_kind=requester.kind,
                requester_id=requester.id,
                step_id=requester.step_id,
                reason=reason,
            ))
            return dict(legacy_plaintext or {})

        if not ref:
            raise CredentialNotFound(
                f"row marked scheme={scheme} but credential_ref is empty"
            )

        # vault_transit, dev_fernet, etc — all delegate to the provider.
        plain = self._kp.decrypt(
            ref, context, reason=reason, requester=requester,
        )
        if not plain:
            return {}
        try:
            return json.loads(plain.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CredentialError("decrypted payload is not JSON") from exc
