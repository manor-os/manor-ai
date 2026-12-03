"""The channels a Workspace service's container is created with, as a sandbox isolation ref.

A service runs with no network (sandbox-service/sandbox/channels.py): its
database channel and the domains it declared (``ServiceSpec.outbound``) are all
it reaches. Both travel to wherever the container is created as the isolation
ref ``workspace-channels:<base64 JSON>`` (packages/core/services/sandbox_isolation.py),
resolved there into the runner's ``channels`` create argument. Nothing in it is
secret. A runner that cannot honour channels refuses the create (the SDK's
``channels`` gate), so a service never starts with a network instead.
"""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

PREFIX = "workspace-channels:"
#: Where the database is inside the container: the in-container forwarder's port.
LOCAL_DATABASE_HOST = "127.0.0.1"
LOCAL_DATABASE_PORT = 5432


def isolation(outbound: tuple[str, ...] | list[str]) -> tuple[str, str]:
    """``(isolation_key, isolation_ref)`` for a service container reaching its database and ``outbound``."""
    body = json.dumps({"database": True, "outbound": sorted(outbound)}, separators=(",", ":"))
    ref = PREFIX + base64.urlsafe_b64encode(body.encode()).decode()
    return "workspace-channels:" + hashlib.sha256(body.encode()).hexdigest()[:16], ref


async def resolve(ref: str) -> dict[str, Any]:
    from packages.core.workspace_service.spec import normalize_domain

    body = json.loads(base64.urlsafe_b64decode(ref[len(PREFIX):].encode()).decode())
    outbound = [normalize_domain(domain) for domain in body.get("outbound") or []]
    return {"channels": {"database": bool(body.get("database")), "outbound": outbound}}


def register() -> None:
    """Make ``workspace-channels:`` refs resolvable (idempotent; sandbox_isolation calls it before resolving)."""
    from packages.core.services.sandbox_isolation import register_isolation_resolver

    register_isolation_resolver(PREFIX, resolve)
