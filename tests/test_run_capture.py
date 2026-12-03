"""Full run captures: sealed in object storage, readable only for their own run, purged after 7 days."""
from __future__ import annotations

import asyncio
import io
import json
import socket
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from packages.core.ai.llm_client import drain_fire_and_forget_writes, fire_and_forget
from packages.core.execution_scope import ExecutionScope, use_scope
from packages.core.services import object_store, run_capture
from packages.core.services.sensitive_data import REDACTED


def _full(run_id: str, step_id: str | None, *, expires_in: timedelta = timedelta(days=1), capture="full", **scope):
    """The scope of a run that keeps a full record until then."""
    expires_at = (datetime.now(timezone.utc) + expires_in).isoformat()
    return use_scope(
        workflow_run_id=run_id, step_id=step_id, capture=capture, capture_expires_at=expires_at, **scope,
    )


@pytest.fixture(autouse=True)
def credential_service(monkeypatch):
    from cryptography.fernet import Fernet

    from packages.core import credentials
    from packages.core.credentials import CredentialService
    from packages.core.credentials.dev_provider import DevKeyProvider

    service = CredentialService(DevKeyProvider(key=Fernet.generate_key().decode()))
    monkeypatch.setattr(credentials, "get_credential_service", lambda: service)
    return service


def _seal(data: bytes = b"secret prompt", *, entity_id: str = "ent_1", purpose: str = "run_capture:run_1") -> bytes:
    return object_store.seal_object(data, entity_id=entity_id, purpose=purpose)


def test_a_sealed_object_opens_only_for_its_own_entity_and_purpose():
    # Catches: a capture readable after being copied to another run's key or another entity.
    sealed = _seal()
    assert b"secret prompt" not in sealed
    assert object_store.open_object(sealed, entity_id="ent_1", purpose="run_capture:run_1") == b"secret prompt"
    for entity_id, purpose in (
        ("ent_2", "run_capture:run_1"), ("ent_1", "run_capture:run_2"), ("ent_1:run_capture", "run_1"),
    ):
        with pytest.raises(ValueError):
            object_store.open_object(sealed, entity_id=entity_id, purpose=purpose)


def test_the_wrapped_key_and_the_ciphertext_are_each_bound_to_entity_and_purpose(credential_service, monkeypatch):
    # Catches: one of the two bindings dropped while the other hides it.
    from packages.core.credentials import Requester
    from packages.core.credentials.base import CredentialDecryptError

    requester = Requester(kind="system", id="test")
    ref, scheme = credential_service.wrap_object_key(entity_id="ent_1", purpose="p", key=b"k" * 32)
    assert credential_service.unwrap_object_key(
        entity_id="ent_1", purpose="p", ref=ref, scheme=scheme, requester=requester, reason="test",
    ) == b"k" * 32
    for entity_id, purpose in (("ent_2", "p"), ("ent_1", "q")):
        with pytest.raises(CredentialDecryptError):
            credential_service.unwrap_object_key(
                entity_id=entity_id, purpose=purpose, ref=ref, scheme=scheme, requester=requester, reason="test",
            )

    sealed = _seal()
    real_unwrap = credential_service.unwrap_object_key
    monkeypatch.setattr(
        credential_service, "unwrap_object_key",
        lambda **kwargs: real_unwrap(**{**kwargs, "entity_id": "ent_1", "purpose": "run_capture:run_1"}),
    )
    for entity_id, purpose in (("ent_2", "run_capture:run_1"), ("ent_1", "run_capture:run_2")):
        with pytest.raises(ValueError, match="InvalidTag"):
            object_store.open_object(sealed, entity_id=entity_id, purpose=purpose)


def _edit_header(sealed: bytes, **changes) -> bytes:
    magic, header, ciphertext = sealed.split(b"\n", 2)
    return b"\n".join([magic, json.dumps({**json.loads(header), **changes}).encode(), ciphertext])


@pytest.mark.parametrize(
    "tamper",
    [
        pytest.param(lambda sealed: sealed[:-1] + bytes([sealed[-1] ^ 1]), id="ciphertext"),
        pytest.param(lambda sealed: sealed[:-20], id="cut-short"),
        pytest.param(lambda sealed: _edit_header(sealed, size=1), id="header-size"),
        pytest.param(lambda sealed: _edit_header(sealed, sealed_at="2020-01-01T00:00:00+00:00"), id="header-time"),
        pytest.param(lambda sealed: _edit_header(sealed, nonce="AAAAAAAAAAAAAAAA"), id="header-nonce"),
        pytest.param(lambda sealed: _edit_header(sealed, key_scheme="legacy_jsonb"), id="plaintext-key-scheme"),
        pytest.param(lambda sealed: _edit_header(sealed, key_ref=None), id="no-key"),
        pytest.param(lambda sealed: _edit_header(sealed, key_ref=7), id="key-not-text"),
        pytest.param(
            lambda sealed: _edit_header(sealed, key_ref=json.loads(_seal(b"other").split(b"\n", 2)[1])["key_ref"]),
            id="key-of-another-object",
        ),
        pytest.param(lambda sealed: sealed.split(b"\n", 1)[0] + b"\n[]\nx", id="header-not-an-object"),
        pytest.param(lambda sealed: sealed.split(b"\n", 1)[0] + b"\n{", id="no-ciphertext"),
        pytest.param(lambda sealed: b"plain text", id="not-sealed"),
    ],
)
def test_a_tampered_object_does_not_open(tamper):
    with pytest.raises(ValueError):
        object_store.open_object(tamper(_seal()), entity_id="ent_1", purpose="run_capture:run_1")


def _key_provider_down(credential_service, monkeypatch):
    from packages.core.credentials import CredentialError

    def unavailable(**_kwargs):
        raise CredentialError("vault is unavailable")

    monkeypatch.setattr(credential_service, "unwrap_object_key", unavailable)


def test_a_key_provider_outage_is_not_a_tampered_object(credential_service, monkeypatch):
    # Catches: a Vault outage reported as a capture that was changed or never kept.
    from packages.core.credentials import CredentialError

    sealed = _seal()
    _key_provider_down(credential_service, monkeypatch)
    with pytest.raises(CredentialError, match="unavailable"):
        object_store.open_object(sealed, entity_id="ent_1", purpose="run_capture:run_1")


@pytest.mark.parametrize(("entity_id", "purpose"), [("", "p"), ("ent_1", "")])
def test_an_object_is_never_sealed_for_nobody(entity_id, purpose):
    with pytest.raises(ValueError):
        _seal(entity_id=entity_id, purpose=purpose)


class _FakeMinio:
    """The MinIO client calls the store makes, over a dict. Like the real one, deletes happen as the errors are read."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.written: dict[str, datetime] = {}  # otherwise just now
        self.refuse_delete: set[str] = set()

    def put_object(self, bucket, key, stream, *, length, content_type):
        self.objects[key] = stream.read(length)

    def get_object(self, bucket, key):
        from minio.error import S3Error

        if key not in self.objects:
            raise S3Error(None, "NoSuchKey", "missing", key, "req", "host")
        body = io.BytesIO(self.objects[key])
        return SimpleNamespace(read=body.read, close=lambda: None, release_conn=lambda: None)

    def list_objects(self, bucket, *, prefix, recursive):
        keys = [key for key in sorted(self.objects) if key.startswith(prefix)]
        if not recursive:
            folders = {prefix + key[len(prefix):].partition("/")[0] + "/" for key in keys}
            return iter([SimpleNamespace(object_name=folder, last_modified=None) for folder in sorted(folders)])
        now = datetime.now(timezone.utc)
        return iter([SimpleNamespace(object_name=key, last_modified=self.written.get(key, now)) for key in keys])

    def remove_object(self, bucket, key):
        self.objects.pop(key, None)

    def remove_objects(self, bucket, targets):
        for target in targets:
            if target.name in self.refuse_delete:
                yield SimpleNamespace(code="AccessDenied")
            else:
                self.objects.pop(target.name, None)


@pytest.mark.asyncio
async def test_the_store_keeps_lists_and_deletes_only_under_the_prefix_it_is_given():
    # Catches: purging run_1 also taking run_10, or a purge with no prefix emptying the bucket.
    client = _FakeMinio()
    store = object_store.MinioObjectStore(client, "bucket")
    for key in ("c/ent_1/run_1/tool/a.json", "c/ent_1/run_1/llm/b.json", "c/ent_1/run_10/tool/c.json"):
        await store.put(key, key.encode())

    assert await store.get("c/ent_1/run_1/llm/b.json") == b"c/ent_1/run_1/llm/b.json"
    assert await store.get("c/ent_1/run_1/missing.json") is None
    assert await store.list("c/ent_1/run_1/") == ["c/ent_1/run_1/llm/b.json", "c/ent_1/run_1/tool/a.json"]

    for prefix in ("", "/", "c/ent_1/run_1"):
        with pytest.raises(ValueError):
            await store.delete_prefix(prefix)
    assert len(client.objects) == 3

    client.refuse_delete = {"c/ent_1/run_1/llm/b.json"}
    with pytest.raises(RuntimeError):
        await store.delete_prefix("c/ent_1/run_1/")
    client.refuse_delete = set()
    await store.delete_prefix("c/ent_1/run_1/")
    assert list(client.objects) == ["c/ent_1/run_10/tool/c.json"]
    await store.delete("c/ent_1/run_10/tool/c.json")
    assert client.objects == {}


@pytest.fixture
def store(monkeypatch):
    client = _FakeMinio()
    store = object_store.MinioObjectStore(client, "bucket")
    store.objects = client.objects
    monkeypatch.setattr(object_store, "object_store", lambda: store)
    return store


@pytest.mark.asyncio
async def test_a_full_run_keeps_each_calls_record_and_reads_it_back(store):
    long_value = "v" * 5000
    with _full("run_1", "draft"):
        await run_capture.write_tool_capture(
            "ent_1", "tcl_1", name="web_search",
            args={
                "query": long_value,
                "api_key": {"nested": "structured-secret"},
                "header": {"name": "Authorization", "value": {"nested": "named-structured-secret"}},
                "nested": {"token": "plain-secret"},
            },
            result="界" * run_capture.RESULT_LIMIT_BYTES,
        )
    with use_scope(workflow_run_id="run_2", step_id="draft"):
        await run_capture.write_tool_capture("ent_1", "tcl_2", name="web_search", args={}, result="ignored")
        run_capture.schedule_tool_capture("ent_1", "tcl_3", name="web_search", args={}, result="ignored")
        await run_capture.drain_run_captures()

    (key, sealed), = store.objects.items()
    assert key == "run-captures/ent_1/run_1/tool/draft/tcl_1.json" and b"web_search" not in sealed
    assert await run_capture.list_run_captures("ent_1", "run_1") == {"tcl_1": "tool"}
    record = await run_capture.load_run_capture("ent_1", "run_1", "tcl_1")
    assert record["tool_name"] == "web_search" and record["args"]["query"] == long_value
    assert "plain-secret" not in str(record)
    assert "structured-secret" not in str(record)
    assert record["args"]["api_key"] == REDACTED
    assert record["args"]["header"]["value"] == REDACTED
    assert record["result_truncated"] is True
    assert run_capture.RESULT_LIMIT_BYTES - 3 < len(record["result"].encode()) <= run_capture.RESULT_LIMIT_BYTES
    assert await run_capture.load_run_capture("ent_1", "run_2", "tcl_1") is None
    assert await run_capture.list_run_captures("ent_1", "run_2") == {}


@pytest.mark.asyncio
async def test_a_scheduled_tool_record_is_the_call_as_it_was_when_it_ended(store):
    # Catches: a record attributed to the next step, or carrying arguments changed after the call.
    args = {"q": 1, "odd": object(), "nan": float("nan")}
    with _full("run_1", "draft"):
        run_capture.schedule_tool_capture(
            "ent_1", "tcl_1", name="t", args=args, result='{"access_token": "plain-secret", "text": "ok \ud800"}',
        )
        args["q"] = 2
    with _full("run_1", "publish"):
        await run_capture.drain_run_captures()

    assert list(store.objects) == ["run-captures/ent_1/run_1/tool/draft/tcl_1.json"]
    record = await run_capture.load_run_capture("ent_1", "run_1", "tcl_1")
    assert record["args"]["q"] == 1 and record["result_truncated"] is False
    assert json.loads(record["result"])["text"].startswith("ok") and "plain-secret" not in record["result"]
    # A route can return it: no NaN, no lone surrogate.
    json.dumps(record, allow_nan=False, ensure_ascii=False).encode("utf-8")


@pytest.mark.asyncio
async def test_an_llm_round_of_a_full_run_gets_the_id_its_token_row_will_use(store):
    usage = {"prompt_tokens": 3, "context_window": {"big": "breakdown"}}
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "tool_calls": [{"function": {
            "name": "connect", "arguments": json.dumps({"site": "s", "token": "plain-secret"}),
        }}]},
    ]
    with _full("run_1", "draft"):
        run_capture.capture_llm_round(
            usage, entity_id="ent_1", model="m", messages=messages,
            tools=[{"function": {"name": "web_search"}}], content="hello",
            tool_calls=[{"name": "connect", "arguments": {"secret": "plain-secret"}}],
        )
    messages.append({"role": "user", "content": "a later round"})
    await run_capture.drain_run_captures()

    record_id = usage["token_usage_log_id"]
    assert await run_capture.list_run_captures("ent_1", "run_1") == {record_id: "llm"}
    record = await run_capture.load_run_capture("ent_1", "run_1", record_id)
    assert record["model"] == "m" and record["tools"] == ["web_search"]
    assert record["usage"] == {"prompt_tokens": 3}
    assert record["response"]["content"] == "hello" and record["response"]["tool_calls"][0]["name"] == "connect"
    assert [message["role"] for message in record["messages"]] == ["user", "assistant"]
    sent = json.loads(record["messages"][1]["tool_calls"][0]["function"]["arguments"])
    assert sent["site"] == "s" and "plain-secret" not in str(record)

    summary_usage = {"prompt_tokens": 3}
    with use_scope(workflow_run_id="run_1", step_id="draft"):
        run_capture.capture_llm_round(
            summary_usage, entity_id="ent_1", model="m", messages=[], tools=[], content="", tool_calls=[],
        )
    await run_capture.drain_run_captures()
    assert "token_usage_log_id" not in summary_usage and len(store.objects) == 1

    # A call its provider client already filed a token row for keeps that row's id.
    recorded_usage = {"prompt_tokens": 3, "token_usage_log_id": "01RECORDED"}
    with _full("run_1", "draft"):
        run_capture.capture_llm_round(
            recorded_usage, entity_id="ent_1", model="m", messages=[], tools=[], content="", tool_calls=[],
        )
    await run_capture.drain_run_captures()
    assert recorded_usage["token_usage_log_id"] == "01RECORDED"
    assert (await run_capture.load_run_capture("ent_1", "run_1", "01RECORDED"))["usage"] == {"prompt_tokens": 3}


async def _run_a_two_call_loop(monkeypatch, *, workspace_id: str = "ws_1"):
    """One tool round, then the summary call after the last allowed round; what was settled and logged."""
    import packages.core.ai.agentic_loop as loop_module
    from packages.core.ai import chat_logger

    async def tool_round(_messages, _tools, **_kwargs):
        return "", [{"id": "call_1", "name": "read_file", "arguments": {"path": "long" * 100}}], {
            "prompt": 10, "completion": 1, "total": 11,
        }

    async def summary(_messages, **_kwargs):
        return "summary", {"prompt": 12, "completion": 2, "total": 14}

    async def tool_executor(_name, _args):
        return json.dumps({"content": "the file's text"})

    settled: list[dict] = []
    rows: list[str] = []

    async def settle(_round, _duration_ms, usage):
        settled.append(dict(usage))

    def log(**_kwargs):
        rows.append(f"tcl_{len(rows)}")
        return rows[-1]

    monkeypatch.setattr(loop_module, "runtime_execute_agentic_round_tool_completion", tool_round)
    monkeypatch.setattr(loop_module, "runtime_execute_agentic_final_completion", summary)
    monkeypatch.setattr(chat_logger, "schedule_tool_call_log", log)
    result = await loop_module.agentic_loop(
        system_prompt="system", user_message="read it", max_rounds=1, tool_executor=tool_executor,
        tools=[{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
        on_llm_usage_settled=settle,
        tool_call_log=chat_logger.ToolCallLogTarget(entity_id="ent_1", source="workflow", workspace_id=workspace_id),
    )
    await run_capture.drain_run_captures()
    assert result.content == "summary" and len(settled) == 2 and len(rows) == 1
    assert "token_usage_log_id" not in result.usage
    return settled, rows


@pytest.mark.asyncio
async def test_a_full_runs_loop_keeps_every_round_and_tool_call_under_its_row_id(store, monkeypatch):
    # Catches: a round (the last summary included) settled under another id than its record's,
    # or a tool record that is not the id of the call's own log row.
    with _full("run_1", "draft", workspace_id="ws_1"):
        settled, rows = await _run_a_two_call_loop(monkeypatch)

    round_ids = [usage["token_usage_log_id"] for usage in settled]
    assert len(set(round_ids)) == 2
    assert await run_capture.list_run_captures("ent_1", "run_1") == {
        **dict.fromkeys(round_ids, "llm"), **dict.fromkeys(rows, "tool"),
    }
    first, last = [await run_capture.load_run_capture("ent_1", "run_1", record_id) for record_id in round_ids]
    assert first["response"]["tool_calls"][0]["name"] == "read_file" and first["tools"] == ["read_file"]
    assert last["response"]["content"] == "summary" and last["tools"] == []
    assert any("the file's text" in str(message.get("content")) for message in last["messages"])
    tool = await run_capture.load_run_capture("ent_1", "run_1", rows[0])
    assert tool["args"] == {"path": "long" * 100} and "the file's text" in tool["result"]


@pytest.mark.parametrize(
    ("capture", "workspace_id"),
    [
        pytest.param("summary", "ws_1", id="summary-run"),
        # Work delegated into another Workspace is not this run's (its token rows name no run either).
        pytest.param("full", "ws_2", id="another-workspace"),
    ],
)
@pytest.mark.asyncio
async def test_a_loop_that_is_not_a_full_runs_own_keeps_nothing(store, monkeypatch, capture, workspace_id):
    with _full("run_1", "draft", workspace_id="ws_1", capture=capture):
        settled, _rows = await _run_a_two_call_loop(monkeypatch, workspace_id=workspace_id)
    assert store.objects == {} and not any("token_usage_log_id" in usage for usage in settled)


@pytest.mark.asyncio
async def test_odd_step_ids_keep_to_their_own_folder_of_the_run(store):
    # Catches: a step id from a workflow definition writing into another run's records or another step's.
    step_ids = [
        None, "unattributed", "_unattributed", ".", "..", "../../../ent_2/run_9", "a/b", "a_b", "a.2fb", "审稿",
        "long" * 25 + "a", "审" * 100, "审" * 99 + "稿", "\ud800",
    ]
    for index, step_id in enumerate(step_ids):
        with _full("run_1", step_id):
            await run_capture.write_tool_capture("ent_1", f"tcl_{index}", name="t", args={}, result="r")

    folders = set()
    for key in store.objects:
        assert key.startswith("run-captures/ent_1/run_1/tool/") and len(key.encode()) < 1024
        folder = key.split("/")[4]
        assert key.count("/") == 5 and folder not in {".", ".."} and len(folder) < 256
        folders.add(folder)
    assert len(folders) == len(step_ids)
    assert len(await run_capture.list_run_captures("ent_1", "run_1")) == len(step_ids)
    assert (await run_capture.load_run_capture("ent_1", "run_1", "tcl_5"))["result"] == "r"

    for record_id in ("a/tcl_5", "../tcl_5", "", "."):
        assert await run_capture.load_run_capture("ent_1", "run_1", record_id) is None
    for entity_id, run_id in (("ent_1", ""), ("ent_1", ".."), ("", "run_1"), ("ent_1", "run_1/tool")):
        with pytest.raises(ValueError):
            await run_capture.purge_run_captures(entity_id, run_id)
        with pytest.raises(ValueError):
            await run_capture.load_run_capture(entity_id, run_id, "tcl_5")
    assert len(store.objects) == len(step_ids)


@pytest.mark.parametrize("broken", ["put", "seal", "arguments", "ids", "not-configured"])
@pytest.mark.asyncio
async def test_a_record_that_cannot_be_kept_never_reaches_the_run(store, monkeypatch, broken):
    class Unprintable:
        def __str__(self):
            raise RuntimeError("no text")

    def boom(*_args, **_kwargs):
        raise RuntimeError("storage is down")

    record_id, value = "tcl_1", "ok"
    if broken == "put":
        monkeypatch.setattr(store, "put", boom)
    elif broken == "seal":
        monkeypatch.setattr(object_store, "seal_object", boom)
    elif broken == "arguments":
        value = Unprintable()
    elif broken == "ids":
        record_id = "../tcl_1"
    else:
        monkeypatch.setattr(object_store, "object_store", lambda: None)

    with _full("run_1", "s"):
        await run_capture.write_tool_capture("ent_1", record_id, name="t", args={"v": value}, result=value)
        run_capture.schedule_tool_capture("ent_1", record_id, name="t", args={"v": value}, result=value)
        run_capture.capture_llm_round(
            {}, entity_id="ent_1" if broken != "ids" else "../ent_2", model="m",
            messages=[{"role": "user", "content": value}], tools=[None, {}], content=value, tool_calls=None,
        )
        await run_capture.drain_run_captures()
    assert store.objects == {}


@pytest.mark.asyncio
async def test_a_record_that_cannot_be_read_now_is_not_reported_as_missing(store, credential_service, monkeypatch):
    # None means the run never kept it (or it was purged); damage and outages are told apart from that.
    from packages.core.credentials import CredentialError

    with _full("run_1", "s"):
        await run_capture.write_tool_capture("ent_1", "tcl_1", name="t", args={}, result="r")
    (key, sealed), = store.objects.items()

    store.objects["run-captures/ent_1/run_2/tool/s/tcl_1.json"] = sealed
    with pytest.raises(ValueError):
        await run_capture.load_run_capture("ent_1", "run_2", "tcl_1")
    store.objects[key] = sealed[:-1]
    with pytest.raises(ValueError):
        await run_capture.load_run_capture("ent_1", "run_1", "tcl_1")

    store.objects[key] = sealed
    with monkeypatch.context() as patch:
        _key_provider_down(credential_service, patch)
        with pytest.raises(CredentialError):
            await run_capture.load_run_capture("ent_1", "run_1", "tcl_1")
    with monkeypatch.context() as patch:
        async def unreachable(_prefix):
            raise ConnectionError("storage is down")

        patch.setattr(store, "list", unreachable)
        for read in (run_capture.list_run_captures("ent_1", "run_1"),
                     run_capture.load_run_capture("ent_1", "run_1", "tcl_1")):
            with pytest.raises(ConnectionError):
                await read
    assert (await run_capture.load_run_capture("ent_1", "run_1", "tcl_1"))["result"] == "r"


@pytest.mark.asyncio
async def test_a_purge_takes_one_runs_records_and_never_claims_one_it_could_not_do(store, monkeypatch):
    for run_id in ("run_1", "run_10"):
        with _full(run_id, "s"):
            await run_capture.write_tool_capture("ent_1", "tcl_1", name="t", args={}, result="r")
    with monkeypatch.context() as patch:
        # Storage taken out of the settings: the caller must not mark the run purged.
        patch.setattr(object_store, "object_store", lambda: None)
        assert await run_capture.list_run_captures("ent_1", "run_1") == {}
        with pytest.raises(RuntimeError):
            await run_capture.purge_run_captures("ent_1", "run_1")
    await run_capture.purge_run_captures("ent_1", "run_1")
    assert await run_capture.list_run_captures("ent_1", "run_1") == {}
    assert await run_capture.list_run_captures("ent_1", "run_10") == {"tcl_1": "tool"}


@pytest.fixture
def worker_db(db_session, monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    monkeypatch.setattr(
        "packages.core.database.create_worker_session",
        lambda: async_sessionmaker(db_session.bind, expire_on_commit=False),
    )
    return db_session


def _full_run_row(run_id: str, *, expires_at: datetime | None, **columns):
    from packages.core.models.workflow import WorkflowRun

    return WorkflowRun(**{
        "id": run_id, "workflow_id": "wf", "entity_id": "ent_1", "attempt_number": 1, "variables": {},
        "step_results": {}, "status": "completed", "capture_expires_at": expires_at,
        "trigger_data": {"x": 1, "_workflow_runtime_context": {"capture": "full", "task_id": "t"}}, **columns,
    })


@pytest.mark.asyncio
async def test_the_hourly_purge_deletes_expired_records_and_the_run_keeps_no_more(worker_db, store, monkeypatch):
    # Catches: a run marked purged whose records are still there, a resumed run whose new
    # records nothing would ever delete, and a purge that makes an old run look active.
    from sqlalchemy import delete, select

    from packages.core.execution_scope import scope_for_run
    from packages.core.models.base import generate_ulid
    from packages.core.models.execution_claim import RuntimeExecutionClaim
    from packages.core.models.workflow import WorkflowRun
    from packages.core.tasks.ai_tasks import _purge_expired_captures

    db_session = worker_db
    await _purge_expired_captures()  # whatever other tests left due
    now = datetime.now(timezone.utc)
    expiry = {
        "done": now - timedelta(minutes=2), "paused": now - timedelta(minutes=1),
        "working": now - timedelta(hours=1), "refused": now - timedelta(hours=2), "kept": now + timedelta(days=1),
    }
    ids = {name: generate_ulid() for name in expiry}
    for name, expires in expiry.items():
        status = {"paused": "paused", "working": "running"}.get(name, "completed")
        db_session.add(_full_run_row(ids[name], expires_at=expires, status=status))
        store.objects[_tool_key(ids[name])] = b"sealed"
    claim_key = f"workflow-run:{ids['working']}"
    db_session.add(RuntimeExecutionClaim(
        claim_key=claim_key, claim_token=generate_ulid(), expires_at=now + timedelta(minutes=10),
    ))
    await db_session.commit()

    async def rows() -> dict[str, WorkflowRun]:
        found = (await db_session.scalars(
            select(WorkflowRun).where(WorkflowRun.id.in_(ids.values())).execution_options(populate_existing=True)
        )).all()
        await db_session.commit()
        return {name: next(row for row in found if row.id == ids[name]) for name in ids}

    with monkeypatch.context() as patch:
        patch.setattr(object_store, "object_store", lambda: None)
        assert await _purge_expired_captures() == 0
    def says_full(row) -> bool:
        return row.trigger_data["_workflow_runtime_context"]["capture"] == "full"

    for name, row in (await rows()).items():
        assert row.capture_expires_at == expiry[name] and says_full(row)
        assert (scope_for_run(row).capture == "full") is (name == "kept")  # nothing is recorded past the expiry

    store._client.refuse_delete.add(_tool_key(ids["refused"]))
    # Two workers may pick up the same hour.
    assert sum(await asyncio.gather(_purge_expired_captures(), _purge_expired_captures())) == 2
    assert set(store.objects) == {_tool_key(ids["refused"]), _tool_key(ids["kept"])}
    after = await rows()
    assert {name for name, row in after.items() if row.capture_expires_at is None} == {"done", "paused"}
    # A run that is working may write back what it read, so it stays due; the others are told to keep nothing more.
    assert {name for name, row in after.items() if says_full(row)} == {"working", "kept"}
    for row in after.values():
        assert row.trigger_data["x"] == 1 and row.trigger_data["_workflow_runtime_context"]["task_id"] == "t"
        assert row.updated_at is None
    with use_scope(scope_for_run(after["paused"]), step_id="s"):
        await run_capture.write_tool_capture("ent_1", "tcl_new", name="t", args={}, result="resumed")
    assert await run_capture.list_run_captures("ent_1", ids["paused"]) == {}

    store._client.refuse_delete.clear()
    store.objects[_tool_key(ids["working"])] = b"sealed later"
    await db_session.execute(delete(RuntimeExecutionClaim).where(RuntimeExecutionClaim.claim_key == claim_key))
    await db_session.commit()
    assert await _purge_expired_captures() == 2
    assert list(store.objects) == [_tool_key(ids["kept"])]
    assert {name for name, row in (await rows()).items() if row.capture_expires_at} == {"kept"}
    assert await _purge_expired_captures() == 0


@pytest.mark.asyncio
async def test_runs_whose_records_cannot_be_deleted_never_hold_back_the_others(worker_db, store):
    # Catches: a full batch of undeletable runs, always the oldest, taking every tick.
    from packages.core.models.base import generate_ulid
    from packages.core.tasks.ai_tasks import _purge_expired_captures

    await _purge_expired_captures()
    now = datetime.now(timezone.utc)
    ids = [generate_ulid() for _ in range(6)]
    for age, run_id in enumerate(ids):
        worker_db.add(_full_run_row(run_id, expires_at=now - timedelta(hours=10 - age)))
        store.objects[_tool_key(run_id)] = b"sealed"
    await worker_db.commit()
    store._client.refuse_delete = {_tool_key(run_id) for run_id in ids[:-1]}

    assert await _purge_expired_captures(limit=2) == 1
    assert _tool_key(ids[-1]) not in store.objects and len(store.objects) == 5

    store._client.refuse_delete = set()
    assert await _purge_expired_captures(limit=2) == 5 and store.objects == {}


@pytest.mark.asyncio
async def test_records_whose_run_is_gone_or_keeps_none_are_swept_until_they_are_deleted(worker_db, store):
    # Catches: "Delete forever" leaving a Workspace's records for good (only its rows named them),
    # a failed delete that is never tried again, and the sweep taking a live run's records.
    from packages.core.models.base import generate_ulid
    from packages.core.models.workspace import Workspace
    from packages.core.services.entity_service import purge_workspace
    from packages.core.tasks.ai_tasks import _sweep_orphaned_captures

    now = datetime.now(timezone.utc)
    gone = Workspace(id=generate_ulid(), entity_id="ent_1", name="Gone", deleted_at=now)
    ids = {name: generate_ulid() for name in ("deleted", "late", "kept", "due", "starting")}
    worker_db.add_all([
        gone,
        _full_run_row(ids["deleted"], expires_at=now + timedelta(days=1), workspace_id=gone.id),
        _full_run_row(ids["late"], expires_at=None),  # purged, then written to
        _full_run_row(ids["kept"], expires_at=now + timedelta(days=1)),
        _full_run_row(ids["due"], expires_at=now - timedelta(days=1)),
    ])  # "starting": its row is not committed yet
    await worker_db.commit()
    for name, run_id in ids.items():
        store.objects[_tool_key(run_id)] = b"sealed"
        if name != "starting":
            store._client.written[_tool_key(run_id)] = now - 2 * run_capture.ORPHAN_AGE
    store.objects["run-captures/odd name/x"] = b"not a record"

    def left() -> set[str]:
        return {name for name, run_id in ids.items() if _tool_key(run_id) in store.objects}

    assert await purge_workspace(worker_db, gone.id)
    await worker_db.commit()
    store._client.refuse_delete = {_tool_key(ids["deleted"])}
    assert await _sweep_orphaned_captures() == 1
    assert left() == {"deleted", "kept", "due", "starting"}
    store._client.refuse_delete = set()
    assert await _sweep_orphaned_captures() == 1
    assert left() == {"kept", "due", "starting"}


def _tool_key(run_id: str) -> str:
    return f"run-captures/ent_1/{run_id}/tool/s/x.json"


# ── Storage that hangs ──


class _HungMinio(_FakeMinio):
    """Every call waits until released."""

    def __init__(self):
        super().__init__()
        self.released = threading.Event()

    def put_object(self, *args, **kwargs):
        assert self.released.wait(30)
        super().put_object(*args, **kwargs)

    def list_objects(self, *args, **kwargs):
        assert self.released.wait(30)
        return super().list_objects(*args, **kwargs)


@pytest.fixture
def hung(monkeypatch):
    client = _HungMinio()
    store = object_store.MinioObjectStore(client, "bucket")
    monkeypatch.setattr(object_store, "object_store", lambda: store)
    yield client
    client.released.set()  # or its threads outlive the test


@pytest.mark.asyncio
async def test_hung_storage_neither_delays_a_run_nor_its_billing_and_writes_past_the_cap_are_dropped(hung, caplog):
    # Catches: pending records piling up without end, the drain of billing writes waiting for (or cancelling
    # them with) records, and the loop's default executor filled with stuck writes.
    billed = []

    async def bill():
        await asyncio.sleep(0.01)
        billed.append(await asyncio.to_thread(lambda: "charged"))

    async with asyncio.timeout(5):
        with _full("run_1", "draft"):
            for index in range(run_capture.PENDING_LIMIT + 20):
                run_capture.schedule_tool_capture("ent_1", f"tcl_{index}", name="t", args={}, result="r")
            usage = {"prompt_tokens": 1}
            run_capture.capture_llm_round(
                usage, entity_id="ent_1", model="m", messages=[], tools=None, content="", tool_calls=None,
            )
        assert usage["token_usage_log_id"]  # its row is written all the same
        fire_and_forget(bill)
        await drain_fire_and_forget_writes()
        assert billed == ["charged"]
        await run_capture.drain_run_captures(timeout_seconds=0.05)

    hung.released.set()
    await run_capture.drain_run_captures()
    assert len(hung.objects) <= run_capture.PENDING_LIMIT
    assert sum("are dropped" in record.getMessage() for record in caplog.records) == 1

    # Storage is back, so records are kept again.
    with _full("run_1", "draft"):
        run_capture.schedule_tool_capture("ent_1", "tcl_back", name="t", args={}, result="r")
    await run_capture.drain_run_captures()
    assert "tcl_back" in await run_capture.list_run_captures("ent_1", "run_1")


def test_a_worker_task_ends_while_its_records_wait_and_keeps_them_when_storage_answers(hung, monkeypatch):
    # Catches: the end of a worker's loop waiting for stuck storage threads, or a task's last records cancelled.
    from packages.core.tasks._runtime import run_in_worker

    monkeypatch.setattr(run_capture, "DRAIN_SECONDS", 0.05)
    monkeypatch.setattr(
        "packages.core.database.engine", SimpleNamespace(dispose=lambda **_kwargs: asyncio.sleep(0)),
    )

    async def work(record_id: str) -> str:
        with _full("run_1", "draft"):
            run_capture.schedule_tool_capture("ent_1", record_id, name="t", args={}, result="r")
        return "done"

    outcome = []
    task = threading.Thread(target=lambda: outcome.append(run_in_worker(work("tcl_1"))), daemon=True)
    task.start()
    task.join(10)
    assert outcome == ["done"]

    hung.released.set()
    monkeypatch.setattr(run_capture, "DRAIN_SECONDS", 5.0)
    assert run_in_worker(work("tcl_2")) == "done"
    assert any(key.endswith("/tcl_2.json") for key in hung.objects)


@pytest.mark.asyncio
async def test_reading_or_purging_hung_storage_fails_soon(hung, monkeypatch):
    monkeypatch.setattr(run_capture, "READ_SECONDS", 0.05)
    monkeypatch.setattr(run_capture, "PURGE_SECONDS", 0.05)
    async with asyncio.timeout(5):
        for call in (
            run_capture.list_run_captures("ent_1", "run_1"), run_capture.load_run_capture("ent_1", "run_1", "tcl_1"),
            run_capture.purge_run_captures("ent_1", "run_1"), run_capture.purge_orphaned_captures("ent_1", "run_1"),
            run_capture.captured_runs(),
        ):
            with pytest.raises(TimeoutError):
                await call


@pytest.mark.asyncio
async def test_the_client_gives_up_on_a_server_that_never_answers(monkeypatch):
    # Catches: the storage client's own defaults (five-minute timeouts, five retries).
    from packages.core import config

    with socket.create_server(("127.0.0.1", 0)) as silent:
        monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(
            MINIO_ENDPOINT=f"http://127.0.0.1:{silent.getsockname()[1]}", MINIO_ACCESS_KEY="access",
            MINIO_SECRET_KEY="secret", MINIO_BUCKET="bucket",
        ))
        monkeypatch.setattr(object_store, "READ_TIMEOUT_SECONDS", 0.1)
        async with asyncio.timeout(10):
            with pytest.raises(Exception, match="(?i)timed out"):
                await object_store.object_store().put("k", b"data")


# ── What a record says ──


async def _kept(result, args=None) -> dict:
    with _full("run_1", "s"):
        await run_capture.write_tool_capture("ent_1", "tcl_1", name="t", args=args or {}, result=result)
    return await run_capture.load_run_capture("ent_1", "run_1", "tcl_1")


_SECRET = "Zq8Lw3Nf7Kd2Vb5Xc9Rt"


@pytest.mark.parametrize("text", [
    pytest.param(json.dumps({"accessToken": _SECRET, "a": {"clientSecret": _SECRET}}), id="camel-keys"),
    pytest.param(json.dumps({"headers": [{"name": "X-Api-Key", "value": _SECRET}]}), id="name-and-value"),
    pytest.param(json.dumps({"body": json.dumps({"refreshToken": _SECRET})}), id="json-in-json"),
    pytest.param(f'Result: {{"access_token": "{_SECRET}", "n": 1}}', id="prefixed"),
    pytest.param(f'```json\n{{"privateKey": "{_SECRET}"}}\n```', id="fenced"),
    pytest.param(f'{{"items": [1, {{"refresh_token": "{_SECRET}', id="truncated"),
    pytest.param(f'Body: "{{\\"access_token\\": \\"{_SECRET}\\", \\"n\\": 1}}"', id="escaped"),
    pytest.param(f"{{'client_secret': '{_SECRET}'}}", id="python-repr"),
    pytest.param(f'got {{"credentials": {{"user": "u", "pin": ["{_SECRET}"]}}}}', id="nested-value"),
    pytest.param(f"OPENAI_API_KEY={_SECRET}", id="assignment"),
    pytest.param(f"curl -H 'X: Bearer {_SECRET}'", id="bearer"),
    pytest.param(f"https://x.test/f?key={_SECRET}&page=2", id="url-key"),
    pytest.param(f"https://x.test/f?page=2&X-Amz-Signature={_SECRET}", id="url-amz"),
    pytest.param(f"https://x.test/f?page=2\\u0026sig={_SECRET}", id="url-sig"),
    pytest.param(f"https://x.test/f?token={_SECRET}#top", id="url-token"),
    pytest.param(f"postgres://app:{_SECRET}@db.test/app", id="url-password"),
    pytest.param(f"-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4\n{_SECRET}", id="private-key-cut"),
    pytest.param(f"ghp_{_SECRET}", id="github"),
    pytest.param(f"github_pat_{_SECRET}", id="github-pat"),
    pytest.param(f"xoxb-12345-{_SECRET}", id="slack"),
    pytest.param(f"AIza{_SECRET}{_SECRET}", id="google"),
    pytest.param(f"sk-proj-{_SECRET}", id="openai"),
])
@pytest.mark.asyncio
async def test_a_credential_in_any_form_is_not_kept(store, text):
    record = await _kept(text, {"input": text, "nested": [text]})
    assert _SECRET not in str(record)


@pytest.mark.asyncio
async def test_what_only_resembles_a_credential_is_kept(store):
    text = (
        "The key findings: revenue rose 12%. Token count: 1234567890, max_tokens=40960000, sort_key: name2024abc. "
        "See https://x.test/?keyword=shoes2024&page_token=abc12345 about the password policy and basic authentication."
    )
    args = {"tokenCount": 12, "keyFindings": ["a"], "nextPageToken": "p2", "secretaryNote": "n", "needs_api_key": True}
    record = await _kept(text, args)
    assert record["result"] == text and record["args"] == args
    assert record["args_truncated"] is record["result_truncated"] is False


@pytest.mark.asyncio
async def test_a_huge_round_is_kept_in_part_and_says_so(store):
    # Catches: a record as large as the conversation (inline images included) held, redacted and stored whole.
    image = "data:image/png;base64," + "A" * 5_000_000
    messages = [
        {"role": "system", "content": "the rules"},
        *({"role": "user", "content": f"turn {index} " + "x " * 150_000} for index in range(30)),
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": image}}]},
        {"role": "assistant", "content": "the newest turn"},
    ]
    usage: dict = {}
    with _full("run_1", "draft"):
        run_capture.capture_llm_round(
            usage, entity_id="ent_1", model="m", messages=messages, tools=None, content="the reply", tool_calls=None,
        )
    await run_capture.drain_run_captures()

    record = await run_capture.load_run_capture("ent_1", "run_1", usage["token_usage_log_id"])
    assert record["truncated"] is True and record["response"]["content"] == "the reply"
    assert len(record["messages"]) == len(messages)
    assert record["messages"][0]["content"] == "the rules"
    assert record["messages"][-1]["content"] == "the newest turn"
    url = record["messages"][-2]["content"][0]["image_url"]["url"]
    assert url.startswith("data:image/png;base64,[cut: ") and len(url) < 100
    assert record["messages"][-3]["content"].startswith("turn 29 ") and "[cut: " in record["messages"][-3]["content"]
    assert len(json.dumps(record)) < run_capture.ROUND_LIMIT * 1.1
    (_key, sealed), = store.objects.items()
    assert len(sealed) < run_capture.ROUND_LIMIT * 1.1


@pytest.mark.asyncio
async def test_a_cut_never_leaves_half_a_credential(store):
    # The cut falls inside each credential; what is left of it must not be kept as ordinary text.
    for tail in (f" ghp_{_SECRET}", f'", "access_token": "{_SECRET}', f" Bearer {_SECRET}"):
        padding = "x " * (run_capture.RESULT_LIMIT_BYTES // 2)
        text = padding[: run_capture.RESULT_LIMIT_BYTES - len(tail) + 8] + tail + " more" * 100
        record = await _kept(text)
        assert record["result_truncated"] is True and _SECRET[:6] not in record["result"]


@pytest.mark.asyncio
async def test_a_record_is_not_written_once_its_run_has_expired(store, monkeypatch):
    # Catches: a write that started before the expiry landing after the purge.
    with _full("run_1", "s", expires_in=timedelta(seconds=-1)):
        await run_capture.write_tool_capture("ent_1", "tcl_1", name="t", args={}, result="r")
    assert store.objects == {}

    real_seal = object_store.seal_object
    sealed = []

    def seal_as_the_run_expires(*args, **kwargs):
        # The run's expiry passes while its record is being sealed.
        monkeypatch.setattr(ExecutionScope, "records_fully", lambda self, now=None: False)
        sealed.append(True)
        return real_seal(*args, **kwargs)

    monkeypatch.setattr(object_store, "seal_object", seal_as_the_run_expires)
    with _full("run_1", "s"):
        await run_capture.write_tool_capture("ent_1", "tcl_2", name="t", args={}, result="r")
    assert sealed and store.objects == {}
