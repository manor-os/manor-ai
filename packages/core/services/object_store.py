"""Object storage (MinIO) and sealed objects, for anything Manor keeps outside the database.

``object_store()`` is ``None`` when ``MINIO_ENDPOINT`` is not configured
(OSS and local setups): callers that must keep something refuse instead of
silently dropping it. A sealed object carries its own AES-256-GCM key,
wrapped by the platform key provider and bound to the entity and a purpose
(``run_capture:<run_id>``), so it opens only for that entity and purpose.

``object_store()`` fails fast and works on its own few threads: storage that
hangs must not hold the default executor, which the rest of the process (and
the end of a worker's loop) waits for. ``patient_object_store()`` is for large
objects someone waits for.
"""
from __future__ import annotations

import asyncio
import base64
import contextvars
import functools
import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable, Literal, Protocol, TypeVar

_MAGIC = b"MANOR-SEALED-OBJECT/1\n"

CONNECT_TIMEOUT_SECONDS = 2.0
READ_TIMEOUT_SECONDS = 5.0
_RETRIES = 1

_T = TypeVar("_T")
IoKind = Literal["write", "read"]
# Writes that hang leave reads their own threads.
_THREADS: dict[IoKind, int] = {"write": 2, "read": 4}


@functools.lru_cache(maxsize=None)
def _executor(kind: IoKind, _pid: int) -> ThreadPoolExecutor:
    return ThreadPoolExecutor(max_workers=_THREADS[kind], thread_name_prefix=f"object-store-{kind}")


async def run_io(kind: IoKind, fn: Callable[..., _T], *args: Any) -> _T:
    """``asyncio.to_thread`` on the storage threads. A fork (a worker child) gets its own."""

    call = functools.partial(contextvars.copy_context().run, fn, *args)
    return await asyncio.get_running_loop().run_in_executor(_executor(kind, os.getpid()), call)


class ObjectStore(Protocol):
    async def get(self, key: str) -> bytes | None: ...

    async def put(self, key: str, data: bytes) -> None: ...

    async def delete(self, key: str) -> None: ...

    async def list(self, prefix: str) -> list[str]: ...

    async def list_folders(self, prefix: str) -> list[str]: ...

    async def last_written(self, prefix: str) -> datetime | None: ...

    async def delete_prefix(self, prefix: str) -> None: ...


class MinioObjectStore:
    """``dedicated``: work on the storage threads; otherwise on the loop's default executor."""

    def __init__(self, client: Any, bucket: str, *, dedicated: bool = True) -> None:
        self._client, self._bucket, self._dedicated = client, bucket, dedicated

    async def _run(self, kind: IoKind, fn: Callable[..., _T], *args: Any) -> _T:
        return await (run_io(kind, fn, *args) if self._dedicated else asyncio.to_thread(fn, *args))

    def _get(self, key: str) -> bytes | None:
        from minio.error import S3Error

        try:
            response = self._client.get_object(self._bucket, key)
        except S3Error as exc:
            if exc.code in {"NoSuchKey", "NoSuchObject"}:
                return None
            raise
        try:
            return response.read()
        finally:
            response.close()
            response.release_conn()

    def _put(self, key: str, data: bytes) -> None:
        self._client.put_object(
            self._bucket, key, io.BytesIO(data), length=len(data), content_type="application/octet-stream",
        )

    def _list(self, prefix: str) -> list[str]:
        return [obj.object_name for obj in self._client.list_objects(self._bucket, prefix=prefix, recursive=True)]

    def _list_folders(self, prefix: str) -> list[str]:
        found = self._client.list_objects(self._bucket, prefix=prefix, recursive=False)
        return [obj.object_name for obj in found if obj.object_name.endswith("/")]

    def _last_written(self, prefix: str) -> datetime | None:
        found = self._client.list_objects(self._bucket, prefix=prefix, recursive=True)
        return max((obj.last_modified for obj in found if obj.last_modified), default=None)

    def _delete_prefix(self, prefix: str) -> None:
        from minio.deleteobjects import DeleteObject

        # A prefix without its closing slash would also take "run_10" with "run_1".
        if not prefix.endswith("/") or not prefix.strip("/"):
            raise ValueError("a delete needs a folder prefix that ends in '/'")
        names = self._list(prefix)
        # The client deletes as its errors are read.
        errors = list(self._client.remove_objects(self._bucket, [DeleteObject(name) for name in names]))
        if errors:
            raise RuntimeError(f"{len(errors)} of {len(names)} objects not deleted: {errors[0].code}")

    async def get(self, key: str) -> bytes | None:
        return await self._run("read", self._get, key)

    async def put(self, key: str, data: bytes) -> None:
        await self._run("write", self._put, key, data)

    async def delete(self, key: str) -> None:
        # Removing an object that is already gone is not an error in S3.
        await self._run("write", self._client.remove_object, self._bucket, key)

    async def list(self, prefix: str) -> list[str]:
        return await self._run("read", self._list, prefix)

    async def list_folders(self, prefix: str) -> list[str]:
        """The folders directly under a folder, each ending in ``/``."""
        return await self._run("read", self._list_folders, prefix)

    async def last_written(self, prefix: str) -> datetime | None:
        """When the newest object under a folder was written; None when there is none."""
        return await self._run("read", self._last_written, prefix)

    async def delete_prefix(self, prefix: str) -> None:
        await self._run("read", self._delete_prefix, prefix)


def _client(endpoint: str, access_key: str, secret_key: str, **options: Any) -> Any:
    from minio import Minio

    return Minio(
        endpoint.replace("http://", "").replace("https://", ""),
        access_key=access_key, secret_key=secret_key, secure=endpoint.startswith("https"), **options,
    )


@functools.lru_cache(maxsize=4)
def _fast_client(_pid: int, endpoint: str, access_key: str, secret_key: str) -> Any:
    """One client per process (a client is not safe across a fork), its timeouts short."""

    import certifi
    import urllib3

    return _client(
        endpoint, access_key, secret_key,
        http_client=urllib3.PoolManager(
            timeout=urllib3.Timeout(connect=CONNECT_TIMEOUT_SECONDS, read=READ_TIMEOUT_SECONDS),
            retries=urllib3.Retry(total=_RETRIES, backoff_factor=0, status_forcelist=[500, 502, 503, 504]),
            maxsize=sum(_THREADS.values()), cert_reqs="CERT_REQUIRED",
            ca_certs=os.environ.get("SSL_CERT_FILE") or certifi.where(),
        ),
    )


def object_store() -> ObjectStore | None:
    """The platform's object storage; None when it is not configured (nothing is kept)."""

    from packages.core.config import get_settings

    settings = get_settings()
    if not settings.MINIO_ENDPOINT:
        return None
    client = _fast_client(
        os.getpid(), settings.MINIO_ENDPOINT, settings.MINIO_ACCESS_KEY, settings.MINIO_SECRET_KEY,
    )
    return MinioObjectStore(client, settings.MINIO_BUCKET)


def patient_object_store() -> ObjectStore | None:
    """The same storage for large objects: the client's own timeouts and retries."""

    from packages.core.config import get_settings

    settings = get_settings()
    if not settings.MINIO_ENDPOINT:
        return None
    client = _client(settings.MINIO_ENDPOINT, settings.MINIO_ACCESS_KEY, settings.MINIO_SECRET_KEY)
    return MinioObjectStore(client, settings.MINIO_BUCKET, dedicated=False)


def _aad(header: bytes, entity_id: str, purpose: str) -> bytes:
    """What the ciphertext is bound to: the header as stored, the entity and the purpose."""

    return header + b"\n" + json.dumps([entity_id, purpose]).encode("utf-8")


def seal_object(data: bytes, *, entity_id: str, purpose: str) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from packages.core.credentials import get_credential_service

    if not entity_id or not purpose:
        raise ValueError("a sealed object needs an entity and a purpose")
    key, nonce = AESGCM.generate_key(bit_length=256), os.urandom(12)
    ref, scheme = get_credential_service().wrap_object_key(entity_id=entity_id, purpose=purpose, key=key)
    header = json.dumps({
        "key_ref": ref, "key_scheme": scheme, "nonce": base64.b64encode(nonce).decode("ascii"),
        "sealed_at": datetime.now(timezone.utc).isoformat(), "size": len(data),
    }).encode("utf-8")
    return _MAGIC + header + b"\n" + AESGCM(key).encrypt(nonce, data, _aad(header, entity_id, purpose))


def open_object(blob: bytes, *, entity_id: str, purpose: str) -> bytes:
    """The data in a sealed object.

    ValueError: changed, or sealed for another entity or purpose; it will never open.
    CredentialError: the key provider could not be asked (an outage). It says
    nothing about the object; try again later.
    """

    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from packages.core.credentials import (
        CredentialDecryptError,
        CredentialNotFound,
        Requester,
        get_credential_service,
    )

    if not blob.startswith(_MAGIC) or b"\n" not in blob[len(_MAGIC):]:
        raise ValueError("not a sealed object")
    raw_header, ciphertext = blob[len(_MAGIC):].split(b"\n", 1)
    try:
        header = json.loads(raw_header)
        key = get_credential_service().unwrap_object_key(
            entity_id=entity_id, purpose=purpose, ref=header["key_ref"], scheme=header["key_scheme"],
            # The audit column holds 64 characters.
            requester=Requester(kind="system", id=purpose[:64]), reason="sealed_object_read",
        )
        return AESGCM(key).decrypt(base64.b64decode(header["nonce"]), ciphertext, _aad(raw_header, entity_id, purpose))
    except (
        CredentialDecryptError, CredentialNotFound, InvalidTag, KeyError, TypeError, AttributeError, ValueError,
    ) as exc:
        raise ValueError(f"the object cannot be opened: {type(exc).__name__}") from exc


__all__ = [
    "MinioObjectStore", "ObjectStore", "object_store", "open_object", "patient_object_store", "run_io", "seal_object",
]
