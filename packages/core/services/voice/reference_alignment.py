"""Known words placed on a recording's clock by the words a recognizer heard.

A caller that already has the words (a song's lyrics, a narration script) needs to
know when each of its lines is heard. Speech-to-text times the words it recognised;
the known words are matched to them in order, and each known line is timed from
its own matched words. A line with too few heard words is left out: its time is
never spread over a guessed span.
"""
from __future__ import annotations

from difflib import SequenceMatcher
import re
import unicodedata
from typing import Any

# One CJK character, or one run of other non-space characters.
_TOKEN_RE = re.compile(r"[぀-ヿ㐀-鿿豈-﫿가-힯]|[^\s぀-ヿ㐀-鿿豈-﫿가-힯]+")
# A whole line that only names a part of the song or a direction: [Chorus], (x2), {Bridge}.
_LABEL_RE = re.compile(r"^\s*[\[({][^\])}]*[\])}]\s*$")
# Hearing singing is not repeatable: a hearing that matches none of the known words is tried again this often.
PLAIN_HEARINGS = 3
# A prompt longer than this is cut by Whisper anyway (224 tokens).
_HINT_WORDS = 160
# Whisper's own signs that a segment was not heard speech: it is silence, or the
# decoder made it up (often its prompt or a subtitle credit).
_MAX_NO_SPEECH_PROB = 0.6
_MIN_AVG_LOGPROB = -1.0


def _key(token: str) -> str:
    return re.sub(r"[^\w]", "", unicodedata.normalize("NFKC", token).casefold())


def reference_lines(text: str) -> list[str]:
    """The text's lines as shown on screen: no blank lines and no part labels."""
    lines = []
    for raw in str(text or "").splitlines():
        line = " ".join(raw.split())
        if line and not _LABEL_RE.match(line) and any(_key(token) for token in _TOKEN_RE.findall(line)):
            lines.append(line)
    return lines


def recognition_hint(text: str, around: float = 0.0) -> str:
    """The known words as a speech-to-text prompt: each distinct line once, cut to the prompt's length.

    ``around`` (0 to 1) is where the heard audio sits in the whole recording; the hint
    is taken from the lines near that point, so an excerpt from a song's last chorus
    is not hinted with its first verse.
    """
    lines, seen = [], set()
    for line in reference_lines(text):
        if line.casefold() not in seen:
            seen.add(line.casefold())
            lines.append(line)
    total = sum(len(line.split()) for line in lines)
    if total <= _HINT_WORDS:
        return " ".join(lines)
    # The first line of a run of about _HINT_WORDS words centred on ``around``.
    target = max(0.0, min(1.0, float(around or 0.0))) * total - _HINT_WORDS / 2
    first, counted = 0, 0
    for index, line in enumerate(lines):
        if counted >= target:
            first = index
            break
        counted += len(line.split())
    else:
        first = len(lines) - 1
    words: list[str] = []
    for line in lines[first:]:
        words += line.split()
        if len(words) >= _HINT_WORDS:
            break
    if len(words) < _HINT_WORDS:
        # Near the end: fill from the lines before.
        for line in reversed(lines[:first]):
            words = line.split() + words
            if len(words) >= _HINT_WORDS:
                break
    return " ".join(words[:_HINT_WORDS])


def segments_report_confidence(segments: list[dict[str, Any]] | None) -> bool:
    return any("no_speech_prob" in item or "avg_logprob" in item for item in segments or [])


def confident_words(words: list[dict[str, Any]], segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The words inside segments the recognizer itself was confident it heard."""
    doubtful = [
        (float(item["start"]), float(item["end"]))
        for item in segments
        if float(item.get("no_speech_prob") or 0.0) > _MAX_NO_SPEECH_PROB
        or float(item.get("avg_logprob") or 0.0) < _MIN_AVG_LOGPROB
    ]
    return [
        word for word in words
        if not any(start - 0.01 <= float(word["start"]) and float(word["end"]) <= end + 0.01
                   for start, end in doubtful)
    ]


def _timed_tokens(words: list[dict[str, Any]]) -> list[tuple[float, float, str]]:
    timed = []
    for item in words:
        try:
            start, end = float(item["start"]), float(item["end"])
        except (KeyError, TypeError, ValueError):
            continue
        # A recogniser can hear several tokens as one word (CJK, "don't-stop"); share its time.
        pieces = [_key(token) for token in _TOKEN_RE.findall(str(item.get("word") or item.get("text") or ""))]
        pieces = [piece for piece in pieces if piece]
        for index, piece in enumerate(pieces):
            share = (end - start) / len(pieces)
            timed.append((start + share * index, start + share * (index + 1), piece))
    return timed


def align_reference_lines(
    reference_text: str,
    heard_words: list[dict[str, Any]],
    *,
    min_share: float = 0.5,
    timing_source: str = "measured_stt_words",
) -> list[dict[str, Any]]:
    """Each known line that was heard, with the start and end of its own heard words.

    Known and heard words are matched in order; only runs of two or more words in a
    row count, so a lone "I" or "the" heard elsewhere times nothing. A line is kept
    when at least ``min_share`` of its words (and at least one run) were heard.
    ``heard_words`` may be recognised line segments instead of words: a line is then
    timed by the bounds of the segments it was heard in (``timing_source`` says which).
    """
    lines = reference_lines(reference_text)
    known: list[tuple[int, str]] = [
        (index, key) for index, line in enumerate(lines)
        for key in (_key(token) for token in _TOKEN_RE.findall(line)) if key
    ]
    heard = sorted(_timed_tokens(heard_words))
    if not known or not heard:
        return []
    matcher = SequenceMatcher(a=[key for _, key in known], b=[key for *_, key in heard], autojunk=False)
    anchors: dict[int, list[tuple[float, float]]] = {}
    for block in matcher.get_matching_blocks():
        if block.size < 2:
            continue
        for step in range(block.size):
            line_index = known[block.a + step][0]
            start, end, _key_text = heard[block.b + step]
            anchors.setdefault(line_index, []).append((start, end))
    aligned, previous_end = [], 0.0
    for line_index in sorted(anchors):
        total = sum(1 for index, _ in known if index == line_index)
        times = anchors[line_index]
        if len(times) < max(1.0, total * min_share):
            continue
        start, end = min(time[0] for time in times), max(time[1] for time in times)
        if start < previous_end - 0.05 or end <= start:
            continue
        aligned.append({
            "start": round(start, 3),
            "end": round(end, 3),
            "text": lines[line_index],
            "line_index": line_index,
            "heard_words": len(times),
            "words": total,
            "timing_source": timing_source,
        })
        previous_end = end
    return aligned
