"""Fresh, short-lived access tokens for the caller's own OAuth connection.

A server-side caller (a Knowledge import, a browser picker that needs a
provider token) asks for the access token of one OAuth account the acting
user may use: an account they own, or one shared with them through an active
``use`` grant (see ``integration_access``). The token is refreshed here with
the stored refresh token when it is close to expiry, so callers never see or
forward the refresh token. Every read goes through the audited credential
lease.

Providers with rotating or single-use grants (Manor-hosted OAuth, Lark) are
refreshed only by the background task, which owns their verification; this
helper returns their current token or asks the person to reconnect.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.credentials import CredentialDecryptError, CredentialProviderUnavailable
from packages.core.models.user import OAuthAccount
from packages.core.services.oauth_account_credentials import (
    _oauth_account_requires_reconnect,
    lease_oauth_account_tokens,
    mark_oauth_account_credential_reconnect_required,
    store_oauth_account_tokens,
)
from packages.core.services.provider_keys import canonical_provider_key

logger = logging.getLogger(__name__)

# A token handed out must stay valid long enough for the caller to use it
# (open a picker, download a file); refresh anything closer to expiry.
DEFAULT_MIN_TOKEN_TTL = timedelta(minutes=5)


class OAuthAccessTokenUnavailable(Exception):
    """No usable access token; ``code`` tells the caller what the person can do."""

    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        message: str,
        provider: str,
        connection_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.provider = provider
        self.connection_id = connection_id

    @property
    def vars(self) -> dict[str, str]:
        values = {"provider": self.provider}
        if self.connection_id:
            values["connection_id"] = self.connection_id
        return values


@dataclass(frozen=True, slots=True)
class OAuthAccessToken:
    access_token: str
    expires_at: datetime | None
    connection_id: str


def _not_connected(provider: str) -> OAuthAccessTokenUnavailable:
    return OAuthAccessTokenUnavailable(
        status_code=409,
        code="integrations.error.oauth_not_connected",
        message="Connect this integration first, then try again.",
        provider=provider,
    )


def _reconnect_required(provider: str, connection_id: str) -> OAuthAccessTokenUnavailable:
    return OAuthAccessTokenUnavailable(
        status_code=409,
        code="integrations.error.oauth_reconnect_required",
        message="This connection needs to be connected again before it can be used.",
        provider=provider,
        connection_id=connection_id,
    )


def _owner_only(provider: str, connection_id: str) -> OAuthAccessTokenUnavailable:
    return OAuthAccessTokenUnavailable(
        status_code=403,
        code="integrations.error.oauth_shared_connection_owner_only",
        message="This connection was shared with you, so its access token stays on the server. Connect your own account to use it here.",
        provider=provider,
        connection_id=connection_id,
    )


def _refresh_unavailable(provider: str, connection_id: str) -> OAuthAccessTokenUnavailable:
    return OAuthAccessTokenUnavailable(
        status_code=503,
        code="integrations.error.oauth_token_unavailable",
        message="The connection could not be refreshed right now. Try again in a moment.",
        provider=provider,
        connection_id=connection_id,
    )


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _token_outlives(expires_at: datetime | None, *, now: datetime, ttl: timedelta) -> bool:
    return expires_at is None or expires_at - now > ttl


async def _select_usable_oauth_account_id(
    db: AsyncSession,
    *,
    user_id: str,
    entity_id: str,
    provider: str,
    connection_id: str | None,
) -> tuple[str, str | None] | None:
    """(account id, owner user id) of the selected usable OAuth account."""
    from packages.core.services.integration_account_service import (
        IntegrationAccountKind,
        list_runtime_integration_accounts,
        select_runtime_integration_account,
    )

    # Expired-but-refreshable personal accounts are included: refreshing them
    # is this helper's job. Access (owner or active use grant) is decided by
    # ``resolve_integration_access`` inside the listing.
    accounts = [
        account
        for account in await list_runtime_integration_accounts(
            db,
            user_id=user_id,
            entity_id=entity_id,
            provider=provider,
            include_unusable_oauth=True,
        )
        if account.kind is IntegrationAccountKind.OAUTH_ACCOUNT
    ]
    selected, _error = select_runtime_integration_account(accounts, connection_id)
    return (selected.id, selected.owner_user_id) if selected is not None else None


async def lease_fresh_oauth_access_token(
    db: AsyncSession,
    *,
    user_id: str,
    entity_id: str,
    provider: str,
    reason: str,
    connection_id: str | None = None,
    min_ttl: timedelta = DEFAULT_MIN_TOKEN_TTL,
    owner_only: bool = False,
) -> OAuthAccessToken:
    """Return a current access token for one OAuth account the user may use.

    ``owner_only`` is for callers that hand the token to the browser: an
    account shared through a use grant is then refused (403), so a grantee
    never receives the owner's raw token. Server-side callers that keep the
    token on the server may use shared accounts.

    Commits the session when it stores a refreshed token or marks the account
    for reconnect, which also releases the row lock before the caller does
    slow provider I/O with the token.

    Raises ``OAuthAccessTokenUnavailable`` when there is no usable account,
    the account must be reconnected, or a refresh or the saved tokens could
    not be reached right now (503, try again).
    """
    from packages.core.services.manor_integration_oauth import is_manor_oauth_provider
    from packages.core.services.provider_keys import provider_key_aliases

    provider = canonical_provider_key(provider)
    selected = await _select_usable_oauth_account_id(
        db,
        user_id=user_id,
        entity_id=entity_id,
        provider=provider,
        connection_id=connection_id,
    )
    if selected is None:
        raise _not_connected(provider)
    account_id, owner_user_id = selected
    if owner_only and owner_user_id != user_id:
        raise _owner_only(provider, account_id)

    row = (await db.execute(
        select(OAuthAccount)
        .where(
            OAuthAccount.id == account_id,
            OAuthAccount.provider.in_(provider_key_aliases(provider)),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if row is None:
        raise _not_connected(provider)
    if owner_only and row.user_id != user_id:
        raise _owner_only(provider, account_id)
    if _oauth_account_requires_reconnect(row):
        raise _reconnect_required(provider, row.id)

    try:
        creds = lease_oauth_account_tokens(
            row,
            requester_id=user_id,
            reason=reason,
            requester_kind="user",
        )
    except CredentialProviderUnavailable:
        # An outage, not this connection: nothing is marked for reconnect.
        raise _refresh_unavailable(provider, account_id) from None
    except CredentialDecryptError:
        mark_oauth_account_credential_reconnect_required(row, provider=provider)
        await db.commit()
        raise _reconnect_required(provider, account_id) from None

    now = datetime.now(timezone.utc)
    access_token = creds.get("access_token")
    expires_at = _as_utc(row.token_expires_at)
    if access_token and _token_outlives(expires_at, now=now, ttl=min_ttl):
        return OAuthAccessToken(access_token, expires_at, row.id)

    refresh_token = creds.get("refresh_token")
    still_current = bool(access_token) and _token_outlives(expires_at, now=now, ttl=timedelta(0))
    if not refresh_token or provider == "lark" or is_manor_oauth_provider(provider):
        if still_current:
            return OAuthAccessToken(access_token, expires_at, row.id)
        if not refresh_token:
            raise _reconnect_required(provider, row.id)
        raise _refresh_unavailable(provider, row.id)

    from packages.core.tasks.oauth_refresh import (
        _is_permanent_refresh_error,
        _mark_oauth_account_reauth_required,
        _permanent_refresh_error,
        refresh_token_via_provider,
    )

    data: dict[str, Any] | None = await refresh_token_via_provider(provider, refresh_token, db=db)
    if _is_permanent_refresh_error(data):
        _mark_oauth_account_reauth_required(row, provider, _permanent_refresh_error(data))
        await db.commit()
        raise _reconnect_required(provider, account_id)
    new_access_token = data.get("access_token") if isinstance(data, dict) else None
    if not isinstance(new_access_token, str) or not new_access_token:
        logger.warning("oauth access token: %s refresh for %s did not complete", provider, row.id)
        if still_current:
            return OAuthAccessToken(access_token, expires_at, row.id)
        raise _refresh_unavailable(provider, row.id)

    store_oauth_account_tokens(
        row,
        access_token=new_access_token,
        refresh_token=data.get("refresh_token") or refresh_token,
        preserve_existing_refresh=False,
        requester_id=user_id,
    )
    expires_in = data.get("expires_in")
    new_expires_at: datetime | None = None
    try:
        if expires_in:
            new_expires_at = now + timedelta(seconds=int(expires_in))
    except (TypeError, ValueError):
        new_expires_at = None
    row.token_expires_at = new_expires_at
    await db.commit()
    return OAuthAccessToken(new_access_token, new_expires_at, account_id)
