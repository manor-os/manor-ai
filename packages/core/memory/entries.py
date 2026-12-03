"""Memory layer files as dated entries: what an entry is and which is oldest.

An entry is one top-level bullet line. remember writes each with the day it
was said (``- [2026-11-13] text``); entries from before that carry no date
and count as older than any dated one. Everything else in a file (headings,
prose, nested bullets, learned blocks) is kept as it is.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^[-*+]\s+(.*)$")
_DATE = re.compile(r"^\[(\d{4}-\d{2}-\d{2})\]\s+")
_BLOCK_OPEN = "<!-- runtime-learning:"
_BLOCK_CLOSE = "<!-- /runtime-learning -->"


@dataclass(frozen=True)
class MemoryEntry:
    index: int  # line number in the file text
    section: str  # heading of the enclosing section, "" under the file title
    date: str  # "" when the entry predates dated writes
    text: str  # without the bullet marker and the date
    rank: int  # position among the section's entries, oldest first


def split_entry_date(body: str) -> tuple[str, str]:
    """Return (date, text) of a bullet body; date is "" when there is none."""
    body = str(body or "").strip()
    match = _DATE.match(body)
    return (match.group(1), body[match.end():].strip()) if match else ("", body)


def dated_bullet(content: str, date: str = "") -> str:
    text = " ".join(str(content or "").split())
    return f"- [{date}] {text}" if date else f"- {text}"


def file_entries(text: str) -> list[MemoryEntry]:
    """The single-line top-level bullets of a memory file, in file order."""
    lines = (text or "").split("\n")
    entries: list[MemoryEntry] = []
    section, in_block, ranks = "", False, {}
    for index, line in enumerate(lines):
        if line.startswith(_BLOCK_OPEN):
            in_block = True
            continue
        if in_block:
            in_block = not line.startswith(_BLOCK_CLOSE)
            continue
        heading = _HEADING.match(line)
        if heading:
            section = heading.group(2).strip() if len(heading.group(1)) > 1 else ""
            continue
        bullet = _BULLET.match(line)
        following = next((other for other in lines[index + 1:] if other.strip()), "")
        # A bullet with indented lines under it is a note someone structured by hand.
        if not bullet or (following.strip() and following[:1] in (" ", "\t")):
            continue
        date, body = split_entry_date(bullet.group(1))
        if not body:
            continue
        ranks[section] = ranks.get(section, -1) + 1
        entries.append(MemoryEntry(index, section, date, body, ranks[section]))
    return entries


def oldest_first(entries: list[MemoryEntry]) -> list[MemoryEntry]:
    """Undated entries first, taken evenly across sections; then by date."""
    return sorted(entries, key=lambda e: (e.date, e.rank if not e.date else 0, e.index))


def without_lines(text: str, dropped: set[int], replaced: dict[int, str] | None = None) -> str:
    """The file without these lines, and without headings left with nothing under them."""
    replaced = replaced or {}
    lines = [replaced.get(i, line) for i, line in enumerate((text or "").split("\n")) if i not in dropped]
    kept: list[str] = []
    for i, line in enumerate(lines):
        heading = _HEADING.match(line)
        if heading and len(heading.group(1)) > 1:
            level = len(heading.group(1))
            body = []
            for other in lines[i + 1:]:
                nested = _HEADING.match(other)
                if nested and len(nested.group(1)) <= level:
                    break
                body.append(other)
            if not any(other.strip() and not _HEADING.match(other) for other in body):
                continue
        kept.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()


# Sections that say what is true rather than how to do one job. A file over its
# limit leaves out every other entry before any of these.
DURABLE_SECTIONS = frozenset({"facts", "stable facts", "decisions"})


def is_durable(entry: MemoryEntry) -> bool:
    return entry.section.strip().lower() in DURABLE_SECTIONS


def fit_entries(text: str, limit: int) -> tuple[str, list[MemoryEntry]]:
    """Fit ``text`` into ``limit`` characters by leaving out entries; return the text and those left out.

    Entries outside the durable sections go first, oldest first; durable ones
    go only when the rest is not enough, also oldest first. Text that is still
    too long without any entry keeps its end, where new lines land.
    """
    text = (text or "").strip()
    if len(text) <= limit:
        return text, []
    lines = text.split("\n")
    entries = file_entries(text)
    order = [*oldest_first([e for e in entries if not is_durable(e)]),
             *oldest_first([e for e in entries if is_durable(e)])]
    size, dropped = len(text), []
    for entry in order:
        if size <= limit:
            break
        dropped.append(entry)
        size -= len(lines[entry.index]) + 1
    shortened = without_lines(text, {entry.index for entry in dropped})
    if len(shortened) > limit:
        tail = shortened[-limit:]
        shortened = tail[tail.find("\n") + 1:] if "\n" in tail else tail
    return shortened, dropped


def newest_within(text: str, limit: int) -> tuple[str, int]:
    """``fit_entries`` with the number of entries left out."""
    shortened, dropped = fit_entries(text, limit)
    return shortened, len(dropped)
