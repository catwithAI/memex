"""Small shared helpers: timestamps, JSON handling, FTS/LIKE sanitizing."""

from __future__ import annotations

import json
import re
import time
from typing import Any, Iterable

# Tokens containing at least one "word" character survive FTS sanitizing.
# Python's \w is Unicode-aware, so CJK text works with the unicode61 tokenizer.
_WORD_RE = re.compile(r"\w", re.UNICODE)


def now_ms() -> int:
    """Current Unix time in milliseconds (the canonical Memex timestamp)."""
    return int(time.time() * 1000)


def parse_json_object(raw: str | bytes | None) -> dict[str, Any]:
    """Best-effort parse of a JSON object column, returning ``{}`` on failure."""
    if not raw:
        return {}
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def parse_json_list(raw: str | bytes | None) -> list[Any]:
    """Best-effort parse of a JSON array column, returning ``[]`` on failure."""
    if not raw:
        return []
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def dump_json(value: Any) -> str:
    """Compact and stable JSON serialization for storage."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def as_json_list(value: Any) -> str:
    """Serialize a list (or a pre-serialized JSON string) for a ``*_json`` column."""
    if value is None:
        return "[]"
    if isinstance(value, str):
        # Already-serialized input: normalize if it parses, otherwise store as a
        # one-element list rather than producing invalid JSON.
        parsed = parse_json_list(value)
        if parsed or value.strip() in ("[]", ""):
            return dump_json(parsed)
        return dump_json([value])
    if isinstance(value, (list, tuple, set)):
        return dump_json(list(value))
    return dump_json([value])


def sanitize_fts_query(query: str) -> str | None:
    """Turn arbitrary user input into a safe FTS5 MATCH expression.

    Each whitespace-separated token is quoted as an FTS phrase, which neutralizes
    operators such as ``OR``, ``NEAR``, ``*``, ``:``, ``-`` and stray quotes.
    Tokens are implicitly AND-ed.  Returns ``None`` when no usable token remains
    so callers can fall back to ``LIKE``.
    """
    if not query:
        return None
    tokens: list[str] = []
    for token in query.split():
        if not _WORD_RE.search(token):
            continue
        tokens.append('"' + token.replace('"', '""') + '"')
    if not tokens:
        return None
    return " ".join(tokens)


def like_pattern(query: str) -> str:
    """Build a ``LIKE ... ESCAPE '\\'`` pattern matching a literal substring."""
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def chunked(items: Iterable[Any], size: int) -> Iterable[list[Any]]:
    """Yield lists of at most ``size`` items."""
    bucket: list[Any] = []
    for item in items:
        bucket.append(item)
        if len(bucket) >= size:
            yield bucket
            bucket = []
    if bucket:
        yield bucket