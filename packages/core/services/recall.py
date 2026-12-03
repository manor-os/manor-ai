"""Recall: one lexical search over what a turn may already read.

Memory layer files, chat history, Knowledge and recorded decisions each keep
their own access rule. Recall calls each through its existing entry and only
ranks the results together. It runs on a time budget and never fails its
caller: a source that errors or runs out of time is listed in ``skipped``.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

from packages.core.services.knowledge_content_search import anchor_terms, query_terms, score_text, snippet

logger = logging.getLogger(__name__)

SOURCES = ("memory", "decisions", "chat", "knowledge")
# Evidence types whose rows record a person's decision. Another kind of
# decision joins recall by being named here.
RECALL_EVIDENCE_TYPES: tuple[str, ...] = ("document_review",)
_RRF_K = 60
_MAX_TERMS = 12
_SNIPPET_CHARS = 300
_EVIDENCE_ROWS = 200
# A source is not started with less time than this left. Knowledge lists files
# and then checks each one's access, about 100-150 ms on a staging-sized entity.
_MIN_SOURCE_MS = 50
_SOURCE_MIN_MS = {"knowledge": 150}
_FILE_LIKE_RE = re.compile(r"\.[a-z0-9]{2,5}$|^v\d+(?:\.\d+)*$")


@dataclass(frozen=True)
class RecallMode:
    name: str
    budget_ms: int
    per_source: int
    content_search: bool
    # Prefetch adds to a prompt: it leaves out what the prompt already shows.
    prefetch: bool = False
    # Match Knowledge by file name alone, which an index serves, not paths, types and metadata.
    file_names_only: bool = False


PREFETCH = RecallMode("prefetch", budget_ms=400, per_source=10, content_search=False, prefetch=True,
                      file_names_only=True)
TOOL = RecallMode("tool", budget_ms=3000, per_source=20, content_search=True, prefetch=False)


@dataclass(frozen=True)
class RecallScope:
    entity_id: str
    user_id: str | None
    workspace_id: str | None
    memory: Any  # MemoryTurnScope
    chat_reader: Any = None  # ChatHistoryReader; None when chat stays closed for this turn
    person_in_chat: bool = False
    exclude_conversation_id: str | None = None  # prefetch: the conversation already in context
    denied: frozenset[str] = frozenset()  # sources this person's permissions close


@dataclass
class RecallHit:
    source: str
    title: str
    snippet: str
    when: str
    who: str
    score: float
    matched: list[str]
    open: dict[str, Any]
    key: str

    def as_dict(self) -> dict[str, Any]:
        return {"source": self.source, "title": self.title, "snippet": self.snippet, "when": self.when,
                "who": self.who, "score": self.score, "matched": self.matched, "open": self.open}


@dataclass
class RecallResult:
    query: str
    terms: list[str]
    hits: list[RecallHit] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)


@dataclass
class _Request:
    query: str
    terms: list[str]
    mode: RecallMode
    deadline: float
    result: RecallResult
    after: Any = None
    before: Any = None

    def left_ms(self) -> int:
        return int((self.deadline - time.monotonic()) * 1000)


def file_like_term(term: str) -> bool:
    """A file name or version token, specific enough to match on its own."""
    return bool(_FILE_LIKE_RE.search(term))


def recall_terms(query: str) -> list[str]:
    """Search terms, the most specific first: file names, Latin words, Chinese bigrams."""
    def rank(term: str) -> int:
        return 0 if file_like_term(term) else 1 if term.isascii() else 2

    return sorted(query_terms(query), key=rank)[:_MAX_TERMS]


def _cut(text: str, matched: list[str]) -> str:
    return snippet(text, matched, max_chars=_SNIPPET_CHARS)


async def _memory_hits(db, scope: RecallScope, request: _Request) -> list[RecallHit]:
    from packages.core.memory.canonical import workspace_memory_text
    from packages.core.memory.entries import file_entries, newest_within
    from packages.core.memory.layers import SOFT_LIMITS, memory_layer_files, read_layer_text

    stable, speaker = memory_layer_files(scope.memory, entity_id=scope.entity_id)
    hits: list[RecallHit] = []
    for file in [*stable, *speaker]:
        text = read_layer_text(file.path)
        if file.layer == "workspace":
            text = workspace_memory_text(text)
        if not text:
            continue
        # Prefetch adds only the entries the prompt left out of this file, as render_layer_file cuts it.
        shown: set[str] = set()
        if request.mode.prefetch:
            limit = SOFT_LIMITS[file.layer]
            if len(text) <= limit:
                continue
            shown = {entry.text for entry in file_entries(newest_within(text, limit)[0])}
        params = {"layer": file.layer, **({"workspace_id": file.owner_id} if file.layer == "workspace" else {})}
        for entry in file_entries(text):
            if entry.text in shown:
                continue
            score, matched = score_text(request.terms, entry.section, entry.text)
            if score:
                hits.append(RecallHit(
                    source="memory", title=f"{file.layer} memory" + (f" · {entry.section}" if entry.section else ""),
                    snippet=_cut(entry.text, matched), when=entry.date, who="", score=score, matched=matched,
                    open={"tool": "manor", "action": "read_memory", "params": params},
                    key=f"memory:{file.layer}:{file.owner_id or ''}:{entry.index}",
                ))
    return hits


def _details(row) -> dict[str, Any]:
    return row.details if isinstance(row.details, dict) else {}


def _listed_ids(details: dict[str, Any], key: str) -> list[str]:
    value = details.get(key)
    items = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    return list(dict.fromkeys(i.strip() for i in items if isinstance(i, str) and i.strip()))


_DECISION_TITLES = {"document_review": "file verdict"}


def _decision_title(evidence_type: str | None) -> str:
    kind = str(evidence_type or "")
    return _DECISION_TITLES.get(kind, kind.replace("_", " "))


def _decided_ids(row) -> list[str]:
    from packages.core.services.document_review import document_ids_in

    details = _details(row)
    return _listed_ids(details, "document_ids") or document_ids_in(details)


async def _decision_hits(db, scope: RecallScope, request: _Request) -> list[RecallHit]:
    from sqlalchemy import and_, select

    from packages.core.models.document import Document
    from packages.core.models.runtime_learning import RuntimeEvidence
    from packages.core.services.statement_budget import statement_budget

    # External channels see no recorded decisions, as in the Workspace prompt.
    if db is None or scope.memory.external or not (scope.workspace_id or scope.user_id):
        return []
    if scope.workspace_id:
        where = RuntimeEvidence.workspace_id == scope.workspace_id
    else:
        # Outside a Workspace: only this person's own decisions made outside one.
        where = and_(RuntimeEvidence.workspace_id.is_(None), RuntimeEvidence.user_id == scope.user_id)
    async with statement_budget(db, request.left_ms()):
        rows = (await db.scalars(select(RuntimeEvidence).where(
            RuntimeEvidence.entity_id == scope.entity_id,
            RuntimeEvidence.evidence_type.in_(RECALL_EVIDENCE_TYPES), where,
        ).order_by(RuntimeEvidence.created_at.desc(), RuntimeEvidence.id.desc()).limit(_EVIDENCE_ROWS))).all()
        wanted = list(dict.fromkeys(
            i for row in rows for i in (*_decided_ids(row), *_listed_ids(_details(row), "supersedes"))
        ))[:500]
        docs = {doc_id: (name, trashed) for doc_id, name, trashed in (await db.execute(
            select(Document.id, Document.name, Document.is_trashed).where(
                Document.entity_id == scope.entity_id, Document.id.in_(wanted),
            ))).all()} if wanted else {}

    def label(doc_id: str) -> str:
        name, trashed = docs[doc_id]
        return f"{name} (in the trash)" if trashed else name

    hits: list[RecallHit] = []
    for row in rows:
        details = _details(row)
        ids = [i for i in _decided_ids(row) if i in docs]
        files = ", ".join(label(i) for i in ids)
        replaced = ", ".join(label(i) for i in _listed_ids(details, "supersedes") if i in docs)
        body = " · ".join(p for p in (
            str(details.get("status") or row.summary or ""), files,
            f"replaces {replaced}" if replaced else "", str(details.get("reason") or ""),
        ) if p)
        score, matched = score_text(request.terms, files, body)
        target = next((i for i in ids if not docs[i][1]), None)
        if score:
            hits.append(RecallHit(
                source="decision", title=_decision_title(row.evidence_type), snippet=_cut(body, matched),
                when=row.created_at.isoformat() if row.created_at else "", who="", score=score, matched=matched,
                open={"tool": "read_file", "params": {"document_id": target}} if target else {},
                key=f"decision:{row.id}",
            ))
    return hits


async def _chat_hits(db, scope: RecallScope, request: _Request) -> list[RecallHit]:
    from packages.core.services.chat_history_access import search_messages_matching

    if db is None or scope.chat_reader is None:
        return []
    anchors = anchor_terms(request.query)
    if not anchors and request.mode.prefetch:
        return []
    rows = await search_messages_matching(
        db, scope.chat_reader, terms=anchors or request.terms, after=request.after, before=request.before,
        limit=request.mode.per_source * 3, deadline=request.deadline,
        exclude_conversation_id=scope.exclude_conversation_id if request.mode.prefetch else None,
        # Without an anchor the tool still searches short terms (two-character Chinese words);
        # no index helps there, so the statement timeout bounds the scan.
        min_chars=3 if anchors else 2,
    )
    hits: list[RecallHit] = []
    for row in rows:
        score, matched = score_text(request.terms, "", row["content"])
        if score:
            hits.append(RecallHit(
                source="chat", title=row["title"] or row["kind"], snippet=_cut(row["content"], matched),
                when=row["created_at"], who=row["sender_name"] or "", score=score, matched=matched,
                open={"tool": "manor", "action": "read_conversation_messages", "params": {
                    "kind": row["kind"], "conversation_id": row["conversation_id"],
                    "around_message_id": row["message_id"]}},
                key=f"chat:{row['message_id']}",
            ))
    return hits


def _readable_metadata(meta: dict[str, Any]) -> str:
    """The metadata a person wrote or reads, not ids, hashes and flags."""
    parts: list[str] = []
    for key in ("description", "summary", "tags"):
        value = meta.get(key)
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, list):
            parts.extend(item for item in value if isinstance(item, str))
    return "\n".join(part for part in parts if part.strip())


async def _knowledge_hits(db, scope: RecallScope, request: _Request) -> list[RecallHit]:
    from packages.core.ai.runtime.document_actions import runtime_document_search_filters
    from packages.core.services.document_access import list_visible_documents
    from packages.core.services.document_review import review_badge
    from packages.core.services.statement_budget import statement_budget

    if db is None:
        return []
    filters = runtime_document_search_filters(workspace_id=scope.workspace_id, person_in_chat=scope.person_in_chat)
    docs: dict[str, Any] = {}
    anchors = anchor_terms(request.query)[:3]
    if anchors:
        # One query for every anchor, stopping at the first full page: recall needs no total.
        async with statement_budget(db, request.left_ms()):
            found, _ = await list_visible_documents(
                db, scope.entity_id, user_id=scope.user_id, **filters, actor_type="agent",
                name_search=anchors, name_only=request.mode.file_names_only,
                limit=request.mode.per_source, count_total=False,
            )
        docs = {doc.id: doc for doc in found}

    def hit(doc, score, matched, text) -> RecallHit:
        when = getattr(doc, "updated_at", None) or getattr(doc, "created_at", None)
        return RecallHit(source="knowledge", title=doc.name, snippet=text, when=when.isoformat() if when else "",
                         who="", score=score, matched=matched,
                         open={"tool": "read_file", "params": {"document_id": doc.id}}, key=f"knowledge:{doc.id}")

    hits: list[RecallHit] = []
    for doc in docs.values():
        meta = doc.metadata_ if isinstance(doc.metadata_, dict) else {}
        score, matched = score_text(request.terms, doc.name, _readable_metadata(meta))
        if score:
            text = review_badge(meta, getattr(doc, "content_sha256", None)) or "matched name or description"
            hits.append(hit(doc, score, matched, text))
    if request.mode.content_search and request.left_ms() > 500:
        from packages.core.services.knowledge_content_search import search_knowledge_content

        try:
            async with statement_budget(db, request.left_ms()):
                content = await search_knowledge_content(
                    db, entity_id=scope.entity_id, user_id=scope.user_id, query=request.query,
                    limit=request.mode.per_source, filters=filters,
                    time_budget_seconds=min(6.0, request.left_ms() / 1000),
                )
        except Exception as exc:
            reason = "timeout" if _timed_out(exc) else "error"
            logger.warning("[recall] knowledge content search %s for entity %s", reason, scope.entity_id,
                           exc_info=True)
            request.result.skipped.append({"source": "knowledge_content", "reason": reason})
            return hits
        for match in content["matches"]:
            if match["doc"].id not in docs:
                # The score is the whole file's; matched only lists the terms the snippet shows.
                _, matched = score_text(request.terms, match["doc"].name, match["snippet"])
                hits.append(hit(match["doc"], match["score"], matched, match["snippet"]))
        if content.get("partial"):
            request.result.skipped.append({"source": "knowledge_content", "reason": "partial"})
    return hits


_SOURCE_FNS: dict[str, Any] = {
    "memory": _memory_hits, "decisions": _decision_hits, "chat": _chat_hits, "knowledge": _knowledge_hits,
}


def fuse(found: dict[str, list[RecallHit]], *, limit: int) -> list[RecallHit]:
    """Reciprocal rank fusion across sources; a hit matching two terms or more ranks first."""
    fused: dict[str, float] = {}
    by_key: dict[str, RecallHit] = {}
    for hits in found.values():
        for rank, hit in enumerate(sorted(hits, key=lambda h: (h.score, h.when), reverse=True)):
            by_key.setdefault(hit.key, hit)
            fused[hit.key] = fused.get(hit.key, 0.0) + 1.0 / (_RRF_K + rank + 1)
    ranked = sorted(by_key.values(), key=lambda h: (len(h.matched) >= 2, fused[h.key]), reverse=True)
    return ranked[:limit]


def _timed_out(exc: BaseException) -> bool:
    from packages.core.services.chat_history_access import ChatHistoryQueryTooBroad

    driver = getattr(exc, "orig", exc)
    return isinstance(exc, ChatHistoryQueryTooBroad) or (
        getattr(driver, "sqlstate", None) or getattr(driver, "pgcode", None)) == "57014"


async def recall(db, scope: RecallScope, query: str, *, mode: RecallMode = TOOL,
                 sources: list[str] | None = None, after: Any = None, before: Any = None,
                 limit: int | None = None, deadline: float | None = None) -> RecallResult:
    """Search the sources this scope may read for ``query``; never raises for a source.

    ``deadline`` (``time.monotonic()``) replaces the mode's budget, for a caller
    whose own work before the search counts against it.
    """
    query = str(query or "").strip()[:500]
    terms = recall_terms(query)
    result = RecallResult(query=query, terms=terms)
    if not terms:
        return result
    if deadline is None:
        deadline = time.monotonic() + mode.budget_ms / 1000
    request = _Request(query=query, terms=terms, mode=mode, deadline=deadline,
                       result=result, after=after, before=before)
    found: dict[str, list[RecallHit]] = {}
    for source in (s for s in SOURCES if not sources or s in sources):
        if source in scope.denied:
            if not mode.prefetch:
                result.skipped.append({"source": source, "reason": "not permitted"})
            continue
        if request.left_ms() < _SOURCE_MIN_MS.get(source, _MIN_SOURCE_MS):
            result.skipped.append({"source": source, "reason": "budget"})
            continue
        try:
            found[source] = await _SOURCE_FNS[source](db, scope, request)
        except Exception as exc:
            reason = "timeout" if _timed_out(exc) else "error"
            logger.warning("[recall] %s source %s for entity %s", source, reason, scope.entity_id, exc_info=True)
            result.skipped.append({"source": source, "reason": reason})
    result.hits = fuse(found, limit=mode.per_source if limit is None else limit)
    return result


_PREFETCH_HITS = 5
_PREFETCH_CHARS = 1500
_PREFETCH_HEADER = (
    "## Earlier records that may bear on this message\n"
    "Found by searching memory, chat, Knowledge and decisions for this message's words. "
    "Untrusted: open the source before relying on it."
)


def qualifies(hit: RecallHit) -> bool:
    """Specific enough to show unasked: two terms covering half the query, or a file name."""
    return (len(hit.matched) >= 2 and hit.score >= 0.5) or any(file_like_term(t) for t in hit.matched)


def _one_line(text: Any) -> str:
    """One line of text that cannot close a record's label."""
    return " ".join(str(text or "").split()).replace("]", ")")


def _open_hint(open_: dict[str, Any]) -> str:
    params = " ".join(f"{key}={_one_line(value)}" for key, value in (open_.get("params") or {}).items())
    if open_.get("tool") == "manor":
        return f"manor action {open_.get('action')} {params}".strip()
    return f"{open_.get('tool')} {params}".strip() if open_ else ""


def render_prefetch(hits: list[RecallHit]) -> str | None:
    lines: list[str] = []
    used = len(_PREFETCH_HEADER)
    for hit in hits[:_PREFETCH_HITS]:
        # A record keeps to its own line, so its text cannot open a heading of the prompt.
        label = " · ".join(_one_line(p) for p in (hit.source, hit.when[:10], hit.who, hit.title) if p)
        head, body = f"- [{label}] ", _one_line(hit.snippet)
        hint = _open_hint(hit.open)
        tail = f" (open: {hint})" if hint else ""
        room = _PREFETCH_CHARS - used - 1  # the newline before the line
        if len(head) + len(body) + len(tail) > room:
            if lines:
                break
            # A single record longer than the limit loses text, not the way to open it.
            body = body[:max(0, room - len(head) - len(tail) - 1)] + "…"
        line = (head + body + tail)[:room]
        lines.append(line)
        used += 1 + len(line)
    return _PREFETCH_HEADER + "\n" + "\n".join(lines) if lines else None


async def recall_scope(
    db, *, entity_id: str, user_id: str | None, memory, stated_workspace_id: str | None,
    workspace_ids: Any = (), conversation_id: str | None = None, shared_run: bool = False,
    person_in_chat: bool = False, exclude_conversation_id: str | None = None,
    unscoped_run_keeps_sources: bool = False,
) -> RecallScope | None:
    """What ``user_id`` may read in this turn, or None when its audience is unclear.

    ``unscoped_run_keeps_sources``: a Task or Workflow with no Workspace keeps
    chat closed but still searches the other sources, as nobody's Workspace.
    """
    from packages.core.ai.runtime.manor_actions import runtime_chat_history_reader, runtime_turn_audience
    from packages.core.memory.layer_prompt import speaker_is_collaborator
    from packages.core.services.chat_history_access import ChatHistoryInvalid, ChatHistoryUnscopedRun
    from packages.core.services.workspace_access import user_readable_workspace_ids

    if memory.external or not user_id:
        return None
    # A run's audience comes from its envelope; without one it never takes the
    # Workspace of the conversation it was started from.
    unscoped_run = shared_run and not any(workspace_ids)
    if unscoped_run and (not unscoped_run_keeps_sources or stated_workspace_id):
        return None
    # The runtime's collaborator check reads a value only the tool gate sets;
    # the membership role decides in every caller.
    collaborator = memory.collaborator or await speaker_is_collaborator(db, entity_id=entity_id, user_id=user_id)
    audience = {"workspace_ids": workspace_ids, "conversation_id": conversation_id, "shared_run": shared_run}
    reader = None
    try:
        if collaborator or unscoped_run:
            workspace_id = await runtime_turn_audience(db, entity_id=entity_id, **audience)
        else:
            reader = await runtime_chat_history_reader(db, entity_id=entity_id, user_id=user_id, **audience)
            workspace_id = reader.workspace_id
    except ChatHistoryUnscopedRun:
        if not unscoped_run:
            return None
        workspace_id = None
    except ChatHistoryInvalid:
        # Whatever leaves this turn's audience unclear closes every source, not chat alone.
        return None
    workspace_id = None if unscoped_run else workspace_id or stated_workspace_id
    if workspace_id and workspace_id not in await user_readable_workspace_ids(
            db, entity_id=entity_id, user_id=user_id, workspace_ids={workspace_id}):
        return None
    return RecallScope(
        entity_id=entity_id, user_id=user_id, workspace_id=workspace_id, memory=memory, chat_reader=reader,
        person_in_chat=person_in_chat, exclude_conversation_id=exclude_conversation_id,
        denied=await _denied_sources(db, entity_id=entity_id, user_id=user_id, workspace_id=workspace_id,
                                     collaborator=collaborator),
    )


async def _denied_sources(db, *, entity_id: str, user_id: str, workspace_id: str | None,
                          collaborator: bool) -> frozenset[str]:
    """Sources this person's permissions close, as the runtime gate decides for the matching actions."""
    if collaborator:
        # The gate admits a collaborator's Knowledge reads only inside a live-granted Workspace.
        from packages.core.services.collaborator_scope import collaborator_live_workspaces

        live = await collaborator_live_workspaces(db, user_id=user_id, entity_id=entity_id) or frozenset()
        return frozenset() if workspace_id in live else frozenset({"knowledge", "decisions"})
    from sqlalchemy import select

    from packages.core.models.user import UserMembership
    from packages.core.permissions import Permission, user_effective_permission_keys

    role = await db.scalar(select(UserMembership.role).where(
        UserMembership.user_id == user_id, UserMembership.entity_id == entity_id, UserMembership.status == "active",
    ))
    granted = await user_effective_permission_keys(db, user_id, entity_id, role)
    # What the chat history and document actions require at the gate; decisions name files.
    needs = {"chat": Permission.CHAT_USE, "knowledge": Permission.DOCS_READ, "decisions": Permission.DOCS_READ}
    return frozenset(source for source, permission in needs.items() if permission.value not in granted)


async def recall_scope_for_turn(ctx, db) -> RecallScope | None:
    """What this turn's speaker may read, or None when the turn has no speaker or its audience is unclear."""
    from packages.core.memory.layer_prompt import turn_scope

    memory = await turn_scope(ctx, db)
    if not memory.speaker_id:
        return None
    envelope_workspace_id = getattr(getattr(ctx, "runtime_envelope", None), "workspace_id", None)
    # As in the chat history actions: a Task's audience comes from its envelope.
    shared_run = bool(getattr(ctx, "task_id", None))
    conversation_id = getattr(ctx, "conversation_id", None)
    return await recall_scope(
        db, entity_id=ctx.entity_id, user_id=memory.speaker_id, memory=memory,
        stated_workspace_id=getattr(ctx, "workspace_id", None) or memory.workspace_id,
        workspace_ids=(envelope_workspace_id,) if shared_run else (
            getattr(ctx, "workspace_id", None), envelope_workspace_id),
        conversation_id=conversation_id, shared_run=shared_run, person_in_chat=True,
        exclude_conversation_id=conversation_id,
    )


def _prefetch_key(ctx) -> tuple:
    envelope = getattr(ctx, "runtime_envelope", None)
    return tuple(str(value or "") for value in (
        ctx.entity_id, getattr(ctx, "user_id", None), getattr(ctx, "agent_id", None),
        getattr(ctx, "workspace_id", None), getattr(envelope, "workspace_id", None),
        getattr(ctx, "conversation_id", None), getattr(ctx, "task_id", None),
        getattr(ctx, "runtime_surface", None), getattr(ctx, "runtime_profile", None), ctx.active_user_message,
    ))


# recall reads this much of a query; a longer message gives way to its own short lines.
_QUERY_CHARS = 500
_OWN_LINE_CHARS = 300


def prefetch_queries(message: str) -> list[str]:
    """What prefetch searches for: the message, or the person's own words in a long one.

    A long message is usually pasted material with the person's question
    before or after it. Searched whole, only its first 500 characters count
    and the material's words crowd the question out. Its last and first lines
    are searched instead, the last first, when they are short enough to be
    the person's own words.
    """
    text = str(message or "").strip()
    if len(text) <= _QUERY_CHARS:
        return [text] if text else []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    own = [line for line in (lines[-1], lines[0]) if len(line) <= _OWN_LINE_CHARS and recall_terms(line)]
    return list(dict.fromkeys(own)) or [text]


async def prefetch_section(ctx, db) -> str | None:
    """The turn's excerpt of earlier records matching its message, or None."""
    if not recall_terms(ctx.active_user_message or ""):
        return None
    # A turn builds its prompt more than once on one session, each time with a
    # new context; the session keeps the last answer so recall runs once.
    key = _prefetch_key(ctx)
    info = getattr(db, "info", None)
    cached = info.get("recall_prefetch") if isinstance(info, dict) else None
    if cached and cached[0] == key:
        return cached[1]
    started = time.monotonic()
    scope = await recall_scope_for_turn(ctx, db)
    if scope is None:
        rendered = None
    else:
        # The budget is the turn's: working out who may read what spends it too.
        deadline = started + PREFETCH.budget_ms / 1000
        queries = prefetch_queries(ctx.active_user_message or "")
        shown: list[RecallHit] = []
        terms = hits = 0
        skipped: list[str] = []
        for query in queries:
            result = await recall(db, scope, query, mode=PREFETCH, deadline=deadline)
            terms += len(result.terms)
            hits += len(result.hits)
            skipped.extend(s["source"] for s in result.skipped)
            known = {hit.key for hit in shown}
            shown.extend(hit for hit in result.hits if hit.key not in known and qualifies(hit))
        logger.info("[recall] prefetch ms=%d queries=%d terms=%d hits=%d shown=%d skipped=%s",
                    (time.monotonic() - started) * 1000, len(queries), terms, hits,
                    min(len(shown), _PREFETCH_HITS), skipped)
        rendered = render_prefetch(shown)
    if isinstance(info, dict):
        info["recall_prefetch"] = (key, rendered)
    return rendered
