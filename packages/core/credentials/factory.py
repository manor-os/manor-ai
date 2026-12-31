"""Process-wide CredentialService factory.

Reads the configured backend from settings and constructs a single
shared CredentialService instance. The factory is lazy + cached so
importing the credentials package never opens a connection to Vault.

Usage:

    from packages.core.credentials import get_credential_service
    creds_svc = get_credential_service()

Tests can override by passing an explicit service into the call sites,
or by patching ``_INSTANCE`` to None and re-calling.
"""
from __future__ import annotations

import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet

from packages.core.config import get_settings
from packages.core.credentials.audit import AuditSink, DBAuditSink, LoggingAuditSink
from packages.core.credentials.base import KeyProvider
from packages.core.credentials.dev_provider import DevKeyProvider
from packages.core.credentials.legacy_provider import LegacyKeyProvider
from packages.core.credentials.service import CredentialService

logger = logging.getLogger(__name__)


_REPO_ROOT = Path(__file__).resolve().parents[3]


def _local_dev_credential_key(deployment_mode: str) -> Optional[str]:
    """Shared Fernet key for local runs that have no Vault and no key set.

    The local setup (``./scripts/dev.sh api`` / ``worker``) runs without
    ``VAULT_TOKEN`` or ``DEV_CREDENTIAL_KEY``. Each process used to generate
    its own random key, so the worker could not decrypt what the API stored
    and nothing stored survived an API restart. Keep one key in the
    git-ignored ``.secrets/`` folder so every local process reads the same
    one. ``MANOR_DEV_CREDENTIAL_KEY_FILE`` overrides the location. Cloud mode
    keeps the old behaviour. Returns None (ephemeral key) when the file
    cannot be used.
    """
    if (deployment_mode or "").strip().lower() == "cloud":
        return None
    path = Path(
        os.environ.get("MANOR_DEV_CREDENTIAL_KEY_FILE")
        or _REPO_ROOT / ".secrets" / "dev_credential.key"
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "w") as handle:
                handle.write(Fernet.generate_key().decode("ascii"))
            logger.warning("Generated a local dev credential key at %s", path)
        key = path.read_text().strip()
    except OSError as exc:
        logger.warning("Cannot use local dev credential key file %s: %s", path, exc)
        return None
    return key or None


def build_key_provider(
    backend: Optional[str] = None,
    *,
    audit_sink: Optional[AuditSink] = None,
) -> KeyProvider:
    """Construct a KeyProvider matching the requested backend.

    ``backend`` defaults to ``CREDENTIAL_BACKEND`` from settings. The
    audit sink is wired into the provider so encrypt/decrypt events are
    recorded even when a caller bypasses CredentialService (rare).
    """
    settings = get_settings()
    backend = (backend or settings.CREDENTIAL_BACKEND).lower()
    sink = audit_sink or _default_audit_sink()

    if backend == "vault":
        if not settings.VAULT_TOKEN:
            logger.warning(
                "CREDENTIAL_BACKEND=vault but VAULT_TOKEN is missing; "
                "using dev credential provider for local/test runtime"
            )
            return DevKeyProvider(
                key=(
                    settings.DEV_CREDENTIAL_KEY
                    or os.environ.get("DEV_CREDENTIAL_KEY")
                    or _local_dev_credential_key(settings.DEPLOYMENT_MODE)
                ),
                audit_sink=sink,
            )
        from packages.core.credentials.vault_provider import VaultKeyProvider

        return VaultKeyProvider(
            addr=settings.VAULT_ADDR,
            token=settings.VAULT_TOKEN,
            transit_key=settings.VAULT_TRANSIT_KEY,
            audit_sink=sink,
        )
    if backend == "dev":
        return DevKeyProvider(
            key=settings.DEV_CREDENTIAL_KEY or None,
            audit_sink=sink,
        )
    if backend == "legacy":
        return LegacyKeyProvider(audit_sink=sink)
    raise ValueError(
        f"unknown CREDENTIAL_BACKEND={backend!r}; expected vault|dev|legacy"
    )


def _default_audit_sink() -> AuditSink:
    """Use the DB sink when DATABASE_URL_SYNC is set, else fall back to
    logging. Tests can pass NullAuditSink explicitly."""
    try:
        return DBAuditSink()
    except Exception as exc:  # noqa: BLE001
        logger.warning("falling back to LoggingAuditSink: %s", exc)
        return LoggingAuditSink()


@lru_cache(maxsize=1)
def get_credential_service() -> CredentialService:
    """Process-wide singleton. Safe to call from any layer."""
    sink = _default_audit_sink()
    kp = build_key_provider(audit_sink=sink)
    logger.info("CredentialService initialised with backend=%s", kp.backend)
    return CredentialService(kp, audit_sink=sink)
