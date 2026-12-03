#!/usr/bin/env python3
"""Encrypt plaintext User.totp_secret values through CredentialService.

    uv run python scripts/migrate_totp_secrets.py            # count only
    uv run python scripts/migrate_totp_secrets.py --apply    # encrypt

Idempotent: encrypted values (``enc:v1:...``) are left alone, so it can be
rerun. Exits 0 when no plaintext secret remains, 2 otherwise.
"""
from __future__ import annotations

import argparse
import asyncio

from sqlalchemy import func, select

from packages.core.credentials.service import CredentialService
from packages.core.database import async_session
from packages.core.models.user import User
from packages.core.services.totp_service import encrypt_plaintext_totp_secrets


async def _count_plaintext(db) -> int:
    return int((await db.execute(
        select(func.count(User.id)).where(
            User.totp_secret.is_not(None),
            User.totp_secret != "",
            User.totp_secret.not_like(f"{CredentialService.TOTP_SECRET_PREFIX}%"),
        )
    )).scalar_one())


async def _run(*, apply: bool, batch_size: int) -> int:
    async with async_session() as db:
        before = await _count_plaintext(db)
        print(f"plaintext_totp_secrets_before={before}")
        if not apply:
            print("dry_run=true; rerun with --apply after verifying Vault readiness")
            return 0 if before == 0 else 2
        result = await encrypt_plaintext_totp_secrets(db, batch_size=batch_size)
        print(
            f"encrypted={result['encrypted']} "
            f"plaintext_totp_secrets_after={result['plaintext_remaining']}"
        )
        return 0 if result["plaintext_remaining"] == 0 else 2


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--batch-size", type=int, default=100)
    args = parser.parse_args()
    return asyncio.run(_run(apply=args.apply, batch_size=max(1, args.batch_size)))


if __name__ == "__main__":
    raise SystemExit(main())
