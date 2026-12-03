"""What a plan's page is shown with before anything of it exists.

The page a person approves is drawn with made-up records, figures and a
finished result standing in for their own. Plain stand-ins ("Sample weekly
promotion" twice, every figure 1,280, an empty results shelf) read as a
broken page, so when a page version is recorded one model call writes what
this business's records, figures and one finished result could look like,
in the Workspace's language. They are kept on the draft beside the page
(``_page_samples``) for the slots they were written for; the preview reads
them, and nothing of them reaches the Workspace that is created.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

PAGE_SAMPLES_FIELD = "_page_samples"
# Different records of each kind at each stage, so a list reads as a list.
RECORDS_PER_SLOT = 2
# Figures a Stat shows when no written one fits: different, so no two tiles read alike.
_PLAIN_FIGURES = (1280, 86, 342, 24, 57, 1530, 12, 418)
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_MAX_TEXT = 2000


def plain_figure(index: int) -> int:
    return _PLAIN_FIGURES[index % len(_PLAIN_FIGURES)]


def _field_kind(value: Any) -> str | None:
    """What a stand-in value is, by the plain sample made for it; None for a value a sample keeps as it is.

    A stored choice (the first of its options) and a date stay: the page reads them through labels
    and the day.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, list):
        return "list of text" if all(isinstance(item, str) for item in value) else None
    if isinstance(value, str) and value.startswith("Sample ") and not _DATE.match(value):
        return "text"
    return None


def slot_key(project_type: str, stage: str) -> str:
    return f"{project_type}|{stage}"


def sample_slots(fields: dict[str, Any]) -> dict[str, Any]:
    """What the draft's page shows that a sample has to fill.

    ``records``: each kind of record at each stage the page reads, with the
    fields a person would have typed; ``stats``: the Stats it shows;
    ``results``: each Flow whose results it lists.
    """
    from packages.core.contracts.project_display import PROJECT_DISPLAY_KEY
    from packages.core.services.workspace_app_designer import AppDesignContext
    from packages.core.services.workspace_app_selfcheck import sample_projects
    from packages.core.services.workspace_app_view import app_view_sections, normalize_app_view_config

    page = fields.get("app_view")
    if not isinstance(page, dict):
        return {}
    try:
        config = normalize_app_view_config(page)
    except ValueError:
        return {}
    stage_labels: dict[str, dict[str, str]] = {}
    for component in config.get("components") or []:
        for block in component.get("blocks") or []:
            source = (config.get("data_sources") or {}).get(block.get("source")) or {}
            if source.get("project_type") and block.get("stage_labels"):
                stage_labels.setdefault(source["project_type"], {}).update(block["stage_labels"])
    context = AppDesignContext.from_draft_fields(fields)
    projects = context.projects()
    records = []
    for sample in sample_projects(context, config):
        typed = {name: kind for name, value in sample["state"].items()
                 if name != PROJECT_DISPLAY_KEY and (kind := _field_kind(value))}
        named = stage_labels.get(sample["project_type"], {}).get(sample["stage"])
        records.append({"slot": slot_key(sample["project_type"], sample["stage"]),
                        "record": sample["project_type"].replace("_", " "), "stage": named or sample["stage"],
                        # Its Flow writes the words its stage reads as on each record; a sample needs them too.
                        **({"status": True} if not named and "status" in (projects.get(sample["project_type"]) or {})
                           .get("display_fields", []) else {}),
                        "fields": typed})
    stats = [{"key": str(stat.get("key") or stat.get("library_key")), "name": stat.get("name") or stat.get("key"),
              **({"unit": stat["unit"]} if stat.get("unit") else {})}
             for stat in fields.get("stats") or [] if isinstance(stat, dict) and (stat.get("key") or stat.get("library_key"))]
    flows = {str(flow.get(key)): flow for flow in fields.get("workflows") or [] if isinstance(flow, dict)
             for key in ("slug", "key", "name") if flow.get(key)}
    results = []
    for section in app_view_sections(config):
        source = str(section.get("source") or "")
        if section.get("block") != "outputs" or not source.startswith("workflow:"):
            continue
        flow = flows.get(source.removeprefix("workflow:")) or {}
        results.append({"section": section["id"], "shelf": section.get("title") or "",
                        "flow": flow.get("name") or section.get("title") or "",
                        **({"about": flow["description"]} if flow.get("description") else {})})
    return {"records": records, "stats": stats, "results": results} if records or stats or results else {}


def _digest(slots: dict[str, Any], language: str) -> str:
    return hashlib.sha256(json.dumps([slots, language], sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def _language(fields: dict[str, Any]) -> str:
    spec = fields.get("_build_spec") if isinstance(fields.get("_build_spec"), dict) else {}
    return str(fields.get("language") or spec.get("language") or "en")


def current_page_samples(fields: dict[str, Any]) -> dict[str, Any]:
    """The samples written for the page the draft holds now, or {} when none are."""
    kept = fields.get(PAGE_SAMPLES_FIELD)
    if not isinstance(kept, dict):
        return {}
    slots = sample_slots(fields)
    return kept if slots and kept.get("for") == _digest(slots, _language(fields)) else {}


def _text(value: Any) -> str | None:
    return value.strip()[:_MAX_TEXT] if isinstance(value, str) and value.strip() else None


def _value(kind: str, value: Any) -> Any:
    if kind == "number":
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None
    if kind == "list of text":
        items = [item.strip()[:200] for item in value if isinstance(item, str) and item.strip()] if isinstance(value, list) else []
        return items[:8] or None
    return _text(value)


def _kept(given: Any, slots: dict[str, Any]) -> dict[str, Any]:
    """What fits of the model's answer: each value of its field's kind, nothing for a slot it did not fill."""
    given = given if isinstance(given, dict) else {}
    records: dict[str, list[dict[str, Any]]] = {}
    written = given.get("records") if isinstance(given.get("records"), dict) else {}
    for slot in slots.get("records") or []:
        rows = written.get(slot["slot"]) if isinstance(written.get(slot["slot"]), list) else []
        kept = []
        for row in rows[:RECORDS_PER_SLOT]:
            if not isinstance(row, dict) or not _text(row.get("title")):
                continue
            values = row.get("values") if isinstance(row.get("values"), dict) else {}
            kept.append({"title": _text(row["title"])[:120], "summary": (_text(row.get("summary")) or "")[:300],
                         **({"status": status[:40]} if slot.get("status") and (status := _text(row.get("status")))
                            else {}),
                         "values": {name: value for name, kind in slot["fields"].items()
                                    if (value := _value(kind, values.get(name))) is not None}})
        if kept:
            records[slot["slot"]] = kept
    figures = given.get("stats") if isinstance(given.get("stats"), dict) else {}
    stats = {stat["key"]: figures[stat["key"]] for stat in slots.get("stats") or []
             if _value("number", figures.get(stat["key"])) is not None}
    finished = given.get("results") if isinstance(given.get("results"), dict) else {}
    results = {}
    for row in slots.get("results") or []:
        result = finished.get(row["section"]) if isinstance(finished.get(row["section"]), dict) else {}
        if _text(result.get("title")):
            results[row["section"]] = {"title": _text(result["title"])[:160],
                                       "summary": (_text(result.get("summary")) or "")[:600]}
    return {"records": records, "stats": stats, "results": results}


async def write_page_samples(fields: dict[str, Any], *, entity_id: str, user_id: str) -> dict[str, Any] | None:
    """Samples for the page ``fields`` holds, written by one model call; None when the kept ones still fit.

    Returns ``{"for", "records": {slot: [{title, summary, values}]}, "stats": {key: figure},
    "results": {section: {title, summary}}}``; on a failed call, what it returns holds nothing
    written, so the preview shows plain stand-ins and the next page version tries again.
    """
    from packages.core.ai.runtime import RUNTIME_WORKSPACE_ARCHITECT_SOURCE
    from packages.core.ai.runtime.completions import runtime_execute_text_completion

    slots = sample_slots(fields)
    language = _language(fields)
    digest = _digest(slots, language) if slots else ""
    kept = fields.get(PAGE_SAMPLES_FIELD)
    if not slots or (isinstance(kept, dict) and kept.get("for") == digest and kept.get("written")):
        return None
    about = " ".join(str(fields.get(key) or "") for key in ("name", "primary_work", "operating_context")).strip()
    try:
        completion = await runtime_execute_text_completion(
            [
                {"role": "system", "content": (
                    "You write what a business's new workspace page is shown with before it is built, so its "
                    "owner sees the page as it will look in use. Write every word in the language given. "
                    f"records: for each slot, {RECORDS_PER_SLOT} different records of that kind at that stage, "
                    "as this business would really have them: a short title that tells it apart from the other, "
                    "a one-line summary, and every listed field with a value of its kind (text: a few concrete "
                    "words or lines with real-looking names and figures; number: a plausible figure; list of "
                    "text: two or three short items). Where a slot has status, also the two to six words a person "
                    "reads for its stage (e.g. 'waiting for the owner'). stats: one plausible current figure for "
                    "each, in its unit. results: for each shelf, the title and a two- or three-sentence summary of "
                    "one result its Flow delivered today. Never write 'sample', 'test', 'example' or a "
                    'placeholder. Return only JSON: {"records": {slot: [{"title", "summary", "status", '
                    '"values": {field: value}}]}, '
                    '"stats": {key: number}, "results": {section: {"title", "summary"}}}.'
                )},
                {"role": "user", "content": json.dumps({
                    "business": about, "language": language,
                    "today": datetime.now(timezone.utc).date().isoformat(), **slots,
                }, ensure_ascii=False)},
            ],
            entity_id=entity_id, user_id=user_id or None,
            source=RUNTIME_WORKSPACE_ARCHITECT_SOURCE, temperature=0.5,
            response_format={"type": "json_object"}, max_tokens=4000,
        )
        text = (completion.content or "").strip()
        written = _kept(json.loads(text[text.find("{"):text.rfind("}") + 1]), slots)
    except Exception:  # noqa: BLE001 - the page still shows, with plain stand-ins
        logger.warning("No written samples for a draft page of entity %s", entity_id, exc_info=True)
        return {"for": digest, "written": False, "records": {}, "stats": {}, "results": {}}
    return {"for": digest, "written": True, **written}


def stand_in_records(samples: list[dict[str, Any]], written: dict[str, Any]) -> list[dict[str, Any]]:
    """``samples`` (one plain record per slot) as the records written for each slot, where there are some."""
    from packages.core.contracts.project_display import PROJECT_DISPLAY_KEY

    rows = []
    for sample in samples:
        records = (written.get("records") or {}).get(slot_key(sample["project_type"], sample["stage"])) or []
        if not records:
            rows.append(sample)
            continue
        for record in records:
            state = {**sample["state"], **record["values"]}
            if PROJECT_DISPLAY_KEY in sample["state"]:
                state[PROJECT_DISPLAY_KEY] = {**sample["state"][PROJECT_DISPLAY_KEY], "title": record["title"],
                                              "summary": record["summary"]}
            if record.get("status"):
                state[PROJECT_DISPLAY_KEY] = {**(state.get(PROJECT_DISPLAY_KEY) or {}), "status": record["status"]}
            rows.append({**sample, "state": state})
    return rows
