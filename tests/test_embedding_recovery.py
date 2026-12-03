"""Regression coverage for embedding task ownership and zombie recovery."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from packages.core.models.base import generate_ulid
from packages.core.models.document import Document, VectorStatus
from packages.core.models.user import Entity


@pytest.fixture(autouse=True)
def _exercise_enabled_embedding_implementation(monkeypatch):
    from packages.core.services import embedding_service

    monkeypatch.setattr(
        embedding_service,
        "_EMBEDDINGS_TEMPORARILY_PAUSED",
        False,
    )


@pytest.mark.asyncio
async def test_embedding_relay_uses_requested_model_and_never_falls_back(monkeypatch):
    import httpx
    import json

    from packages.core.services import dashboard_http, embedding_service, model_gateway

    model = "openai/text-embedding-3-small"
    route = model_gateway.ModelGatewayRoute("opaque-relay", "https://relay.test/v1", "openai", "official", "model_relay:test")
    resolver = AsyncMock(return_value=route)
    billing_resolver = AsyncMock(return_value=None)
    official = AsyncMock(side_effect=AssertionError("relay must not fall back"))
    monkeypatch.setattr(model_gateway, "resolve_platform_model_relay", resolver)
    monkeypatch.setattr(model_gateway, "resolve_official_model_route", official)
    monkeypatch.setattr(embedding_service, "_resolve_embedding_config_from_billing_context", billing_resolver)
    monkeypatch.setattr(embedding_service, "_get_embedding_config", lambda: {
        "model": "mxbai-embed-large", "api_key": "", "base_url": "http://ollama:11434/v1", "dimensions": 3})
    billed = AsyncMock()
    monkeypatch.setattr(embedding_service, "_bill_embedding", billed)
    monkeypatch.setattr(embedding_service, "EMBEDDING_CACHE_TTL_SECONDS", 0)
    requests = []

    def respond(request):
        requests.append(request)
        body = json.loads(request.content)
        assert body["model"] == "text-embedding-3-small"
        return httpx.Response(200, json={"data": [
            {"index": index, "embedding": [1., 0., 0.]} for index, _ in enumerate(body["input"])],
            "usage": {"total_tokens": 3}})

    monkeypatch.setattr(dashboard_http, "_resolve_public_host", AsyncMock(return_value=("93.184.216.34",)))
    monkeypatch.setattr(dashboard_http, "create_public_https_transport", lambda _target: httpx.MockTransport(respond))
    assert await embedding_service.generate_embedding("Hello", model=model) == [1., 0., 0.]
    assert await embedding_service.generate_embeddings_batch(["one", "two"], model=model) == [[1., 0., 0.]] * 2
    assert all(str(request.url) == route.base_url + "/embeddings" for request in requests)
    assert all(request.headers["authorization"] == "Bearer " + route.api_key for request in requests)
    assert all(call.args == ("embedding", model) for call in resolver.await_args_list)
    assert all(call.kwargs["cfg"]["platform_relay"] and not call.kwargs["cfg"].get("byok") for call in billed.await_args_list)
    official.assert_not_awaited()
    assert (await embedding_service._embedding_relay_config("text-embedding-3-small", 3))["model"] == model
    assert resolver.await_args.args == ("embedding", model)

    resolver.reset_mock()
    billing_resolver.return_value = {"api_key": "own-key", "base_url": "https://own.test/v1", "model": model,
                                     "dimensions": 3, "byok": True}
    assert (await embedding_service._resolve_embedding_config(model))["byok"] is True
    resolver.assert_not_awaited()
    billing_resolver.return_value = None
    resolver.side_effect = ValueError("relay unavailable")
    with pytest.raises(RuntimeError, match="relay is unavailable"):
        await embedding_service.generate_embedding("Hello", model=model)
    official.assert_not_awaited()
    assert len(requests) == 2


def test_embedding_tasks_remain_routed_while_periodic_sweep_is_paused():
    from packages.core.celery_app import celery_app
    from packages.core.queues import CeleryQueue, TASK_QUEUES
    from packages.core.tasks.ai_tasks import process_document_embeddings

    assert process_document_embeddings.soft_time_limit == 6_900
    assert process_document_embeddings.time_limit == 7_200
    assert process_document_embeddings.time_limit > process_document_embeddings.soft_time_limit
    assert "embedding-sweep-pending" not in celery_app.conf.beat_schedule
    assert TASK_QUEUES["embeddings.sweep_pending"] == CeleryQueue.HEAVY
    assert TASK_QUEUES["packages.core.tasks.ai_tasks.process_document_embeddings"] == CeleryQueue.HEAVY


@pytest.mark.asyncio
async def test_fresh_processing_document_skips_duplicate_delivery(db_session, monkeypatch):
    from packages.core.services import embedding_service

    now = datetime.now(timezone.utc)
    doc = Document(
        id=generate_ulid(),
        entity_id=generate_ulid(),
        name="duplicate.md",
        vector_status=VectorStatus.PROCESSING,
        updated_at=now,
        metadata_={
            "indexing": {
                "run_id": "existing-run",
                "step": "embedding",
                "heartbeat_at": now.isoformat(),
            }
        },
    )
    db_session.add(doc)
    await db_session.commit()

    resolver = AsyncMock()
    monkeypatch.setattr(embedding_service, "_resolve_embedding_config", resolver)

    assert await embedding_service.index_document(db_session, doc.id) is True
    resolver.assert_not_awaited()

    await db_session.refresh(doc)
    assert doc.vector_status == VectorStatus.PROCESSING
    assert doc.metadata_["indexing"]["run_id"] == "existing-run"


@pytest.mark.asyncio
async def test_duplicate_delivery_cannot_mark_active_missing_file_as_skipped(
    db_session,
    monkeypatch,
):
    from packages.core.services import embedding_service

    now = datetime.now(timezone.utc)
    doc = Document(
        id=generate_ulid(),
        entity_id=generate_ulid(),
        name="active.pdf",
        fs_path="missing/active.pdf",
        vector_status=VectorStatus.PROCESSING,
        updated_at=now,
        metadata_={
            "indexing": {
                "run_id": "active-run",
                "step": "embedding",
                "heartbeat_epoch": now.timestamp(),
            }
        },
    )
    db_session.add(doc)
    await db_session.commit()

    file_check = AsyncMock()
    monkeypatch.setattr(embedding_service, "_resolve_embedding_config", file_check)

    assert await embedding_service.index_document(db_session, doc.id) is True
    file_check.assert_not_awaited()
    await db_session.refresh(doc)
    assert doc.vector_status == VectorStatus.PROCESSING
    assert doc.metadata_["indexing"]["run_id"] == "active-run"


@pytest.mark.asyncio
async def test_delayed_queue_delivery_does_not_reindex_ready_document(db_session, monkeypatch):
    from packages.core.services import embedding_service

    doc = Document(
        id=generate_ulid(),
        entity_id=generate_ulid(),
        name="already-ready.md",
        vector_status=VectorStatus.READY,
    )
    db_session.add(doc)
    await db_session.commit()

    resolver = AsyncMock()
    monkeypatch.setattr(embedding_service, "_resolve_embedding_config", resolver)

    assert await embedding_service.index_document(db_session, doc.id, allow_ready=False) is True
    resolver.assert_not_awaited()
    await db_session.refresh(doc)
    assert doc.vector_status == VectorStatus.READY


@pytest.mark.asyncio
async def test_lost_indexing_run_cannot_overwrite_cancelled_document(db_session):
    from packages.core.services.embedding_service import (
        _IndexingClaimLost,
        _update_document_indexing_progress,
    )

    now = datetime.now(timezone.utc)
    doc = Document(
        id=generate_ulid(),
        entity_id=generate_ulid(),
        name="cancelled.md",
        vector_status=VectorStatus.PROCESSING,
        updated_at=now,
        metadata_={
            "indexing": {
                "run_id": "old-run",
                "step": "embedding",
                "heartbeat_at": now.isoformat(),
            }
        },
    )
    db_session.add(doc)
    await db_session.commit()

    original_updated_at = doc.updated_at
    await _update_document_indexing_progress(
        db_session,
        doc.id,
        "old-run",
        step="embedding",
        progress=60,
        total_chunks=2,
        current_chunk=1,
    )
    await db_session.refresh(doc)
    assert doc.updated_at == original_updated_at
    assert isinstance(doc.metadata_["indexing"]["heartbeat_epoch"], (int, float))

    doc.vector_status = VectorStatus.SKIPPED
    await db_session.commit()

    with pytest.raises(_IndexingClaimLost):
        await _update_document_indexing_progress(
            db_session,
            doc.id,
            "old-run",
            step="storing",
            progress=95,
            total_chunks=1,
            current_chunk=1,
        )

    await db_session.refresh(doc)
    assert doc.vector_status == VectorStatus.SKIPPED


@pytest.mark.asyncio
async def test_recovery_sweep_requeues_stale_rows_and_bounds_retries(db_session):
    from packages.core.tasks.embedding_tasks import recover_stale_embedding_documents

    now = datetime.now(timezone.utc)
    stale_at = now - timedelta(minutes=20)
    fresh_at = now - timedelta(seconds=30)
    active_entity = Entity(id=generate_ulid(), name="Active entity")

    stale = Document(
        id=generate_ulid(),
        entity_id=active_entity.id,
        name="stale.md",
        vector_status=VectorStatus.PROCESSING,
        # Heartbeat, not content-version updated_at, determines liveness.
        updated_at=fresh_at,
        metadata_={
            "indexing": {
                "run_id": "lost-run",
                "recovery_attempts": 0,
                "heartbeat_epoch": stale_at.timestamp(),
            }
        },
    )
    exhausted = Document(
        id=generate_ulid(),
        entity_id=active_entity.id,
        name="exhausted.md",
        vector_status=VectorStatus.PROCESSING,
        updated_at=stale_at,
        metadata_={"indexing": {"run_id": "lost-again", "recovery_attempts": 3}},
    )
    pending = Document(
        id=generate_ulid(),
        entity_id=active_entity.id,
        name="undispatched.md",
        vector_status=VectorStatus.PENDING,
        updated_at=stale_at,
    )
    workspace_deleted = Document(
        id=generate_ulid(),
        entity_id=active_entity.id,
        name="deleted-workspace.md",
        vector_status=VectorStatus.PENDING,
        updated_at=stale_at,
        metadata_={
            "indexing": {
                "step": "blocked",
                "blocked_reason": "workspace_deleted",
            }
        },
    )
    fresh = Document(
        id=generate_ulid(),
        entity_id=active_entity.id,
        name="live.md",
        vector_status=VectorStatus.PROCESSING,
        updated_at=stale_at,
        metadata_={
            "indexing": {
                "run_id": "live-run",
                "recovery_attempts": 0,
                "heartbeat_epoch": fresh_at.timestamp(),
            }
        },
    )
    trashed = Document(
        id=generate_ulid(),
        entity_id=active_entity.id,
        name="trashed.md",
        vector_status=VectorStatus.PENDING,
        is_trashed=True,
        updated_at=stale_at,
        metadata_={"indexing": {"blocked_reason": "workspace_deleted"}},
    )
    quarantined = Document(
        id=generate_ulid(),
        entity_id=active_entity.id,
        name="quarantined.md",
        vector_status=VectorStatus.PENDING,
        quarantine_status="quarantined",
        updated_at=stale_at,
        metadata_={"indexing": {"blocked_reason": "workspace_deleted"}},
    )
    deleted_entity = Entity(
        id=generate_ulid(),
        name="Deleted entity",
        deleted_at=now,
    )
    deleted_entity_document = Document(
        id=generate_ulid(),
        entity_id=deleted_entity.id,
        name="deleted-entity.md",
        vector_status=VectorStatus.PENDING,
        updated_at=stale_at,
        metadata_={"indexing": {"blocked_reason": "workspace_deleted"}},
    )
    missing_entity_document = Document(
        id=generate_ulid(),
        entity_id=generate_ulid(),
        name="missing-entity.md",
        vector_status=VectorStatus.PENDING,
        updated_at=stale_at,
        metadata_={"indexing": {"blocked_reason": "workspace_deleted"}},
    )
    db_session.add_all(
        [
            stale,
            exhausted,
            pending,
            workspace_deleted,
            fresh,
            trashed,
            quarantined,
            active_entity,
            deleted_entity,
            deleted_entity_document,
            missing_entity_document,
        ]
    )
    await db_session.commit()

    result = await recover_stale_embedding_documents(
        db_session,
        now=now,
        processing_stale_seconds=300,
        pending_stale_seconds=120,
        max_recoveries=3,
        limit=10,
    )

    assert set(result["requeued"]) == {stale.id, pending.id, workspace_deleted.id}
    assert result["failed"] == [exhausted.id]

    for doc in (
        stale,
        exhausted,
        pending,
        workspace_deleted,
        fresh,
        trashed,
        quarantined,
        deleted_entity_document,
        missing_entity_document,
    ):
        await db_session.refresh(doc)

    assert stale.vector_status == VectorStatus.PENDING
    assert stale.metadata_["indexing"]["recovery_attempts"] == 1
    assert stale.metadata_["indexing"]["step"] == "queued"
    assert "run_id" not in stale.metadata_["indexing"]
    assert pending.vector_status == VectorStatus.PENDING
    assert pending.metadata_["indexing"]["step"] == "queued"
    assert workspace_deleted.vector_status == VectorStatus.PENDING
    assert workspace_deleted.metadata_["indexing"]["step"] == "queued"
    assert "blocked_reason" not in workspace_deleted.metadata_["indexing"]
    assert "blocked_at" not in workspace_deleted.metadata_["indexing"]
    assert trashed.metadata_["indexing"]["blocked_reason"] == "workspace_deleted"
    assert quarantined.metadata_["indexing"]["blocked_reason"] == "workspace_deleted"
    assert deleted_entity_document.metadata_["indexing"]["blocked_reason"] == "workspace_deleted"
    assert missing_entity_document.metadata_["indexing"]["blocked_reason"] == "workspace_deleted"
    assert exhausted.vector_status == VectorStatus.FAILED
    assert exhausted.metadata_["indexing"]["error_code"] == "stale_heartbeat"
    assert exhausted.metadata_["indexing"]["recovery_attempts"] == 4
    assert fresh.vector_status == VectorStatus.PROCESSING
    assert fresh.metadata_["indexing"]["run_id"] == "live-run"

    immediate_repeat = await recover_stale_embedding_documents(
        db_session,
        now=now + timedelta(seconds=30),
        processing_stale_seconds=300,
        pending_stale_seconds=120,
        max_recoveries=3,
        limit=10,
    )
    assert immediate_repeat == {"requeued": [], "failed": []}


@pytest.mark.asyncio
async def test_ollama_batch_refreshes_progress_after_each_chunk(monkeypatch):
    from packages.core.services import embedding_service

    monkeypatch.setattr(
        embedding_service,
        "_resolve_embedding_config",
        AsyncMock(
            return_value={
                "api_key": "ollama",
                "base_url": "http://ollama:11434/v1",
                "model": "mxbai-embed-large",
                "dimensions": 3,
            }
        ),
    )
    monkeypatch.setattr(
        embedding_service,
        "generate_embedding",
        AsyncMock(side_effect=[[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]),
    )
    monkeypatch.setattr(
        embedding_service.cache,
        "get_many",
        AsyncMock(return_value=[None, None, None]),
    )
    monkeypatch.setattr(embedding_service.cache, "set_many", AsyncMock(return_value=True))
    progress = AsyncMock()

    result = await embedding_service.generate_embeddings_batch(
        ["one", "two", "three"],
        on_progress=progress,
    )

    assert len(result) == 3
    assert [call.args[0] for call in progress.await_args_list] == [1, 2, 3]


@pytest.mark.asyncio
async def test_embedding_chunk_cache_resumes_without_recomputing_hits(monkeypatch):
    from packages.core.services import embedding_service

    monkeypatch.setattr(
        embedding_service,
        "_resolve_embedding_config",
        AsyncMock(
            return_value={
                "api_key": "ollama",
                "base_url": "http://ollama:11434/v1",
                "model": "mxbai-embed-large",
                "dimensions": 3,
            }
        ),
    )
    generate = AsyncMock(return_value=[0.0, 1.0, 0.0])
    monkeypatch.setattr(embedding_service, "generate_embedding", generate)
    cache_get = AsyncMock(return_value=[[1.0, 0.0, 0.0], None])
    cache_set = AsyncMock(return_value=True)
    monkeypatch.setattr(embedding_service.cache, "get_many", cache_get)
    monkeypatch.setattr(embedding_service.cache, "set_many", cache_set)
    progress = AsyncMock()

    result = await embedding_service.generate_embeddings_batch(
        ["cached secret text", "new secret text"],
        cache_namespace="entity-1",
        on_progress=progress,
    )

    assert result == [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]
    generate.assert_awaited_once_with("new secret text", model=None)
    assert [call.args[0] for call in progress.await_args_list] == [1, 2]
    cache_keys = cache_get.await_args.args[0]
    assert all("secret text" not in key for key in cache_keys)
    cache_set.assert_awaited_once()
