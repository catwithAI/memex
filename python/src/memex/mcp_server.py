"""Stdio MCP server exposing Memex as AI-friendly tools.

Run with ``memex-mcp`` (or ``python -m memex.mcp_server``).  All tools resolve
``MEMEX_DATA_DIR`` at call time so the server picks up the right data directory
without extra configuration.
"""

from __future__ import annotations

import sys
from typing import Any

from mcp.server.fastmcp import FastMCP

from .config import Config, load_config
from .memory_store import MemoryStore
from .raw_store import RawStore
from .util import now_ms

HOUR_MS = 60 * 60 * 1000

mcp = FastMCP("memex")


def _config() -> Config:
    return load_config()


def _raw_store() -> RawStore:
    return RawStore(_config().raw_db_path)


def _memory_summary(config: Config) -> dict[str, Any]:
    if not config.memory_db_path.exists():
        return {
            "exists": False,
            "path": str(config.memory_db_path),
            "sessions": 0,
            "memories": 0,
            "patterns": 0,
            "cursor": 0,
            "l1_cursor": 0,
            "l2_cursor": 0,
            "recent_digest_runs": [],
        }
    store = MemoryStore(config.memory_db_path)
    try:
        counts = store.get_counts()
        cursor = store.get_cursor("events")
        l2_cursor = store.get_cursor("l2_sessions")
        recent_digest_runs = store.get_recent_digest_runs(limit=3)
    finally:
        store.close()
    return {
        "exists": True,
        "path": str(config.memory_db_path),
        "cursor": cursor,
        "l1_cursor": cursor,
        "l2_cursor": l2_cursor,
        "recent_digest_runs": recent_digest_runs,
        **counts,
    }


@mcp.tool()
def get_timeline(
    hours: int = 24,
    start_ts: int | None = None,
    end_ts: int | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Return activity spans with summary stats.

    Args:
        hours: Lookback window when explicit timestamps are not supplied.
        start_ts: Optional inclusive start, Unix epoch milliseconds.
        end_ts: Optional inclusive end, Unix epoch milliseconds (defaults to now).
        limit: Maximum number of spans to return (most recent first, then
            re-sorted chronologically).
    """
    end = int(end_ts) if end_ts is not None else now_ms()
    start = int(start_ts) if start_ts is not None else end - int(hours) * HOUR_MS
    return _raw_store().get_timeline(start, end, limit=limit)


@mcp.tool()
def search_raw(
    query: str,
    source: str | None = None,
    hours: int | None = None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """Full-text search the raw event stream (commands, pages, clipboard, …).

    Args:
        query: Free-text query; FTS5 syntax is sanitized automatically.
        source: Optional source filter (terminal, browser, system, clipboard,
            im — Feishu / DingTalk / Slack OCR).
        hours: Optional lookback window in hours.
        limit: Maximum number of events to return.
    """
    start_ts = now_ms() - int(hours) * HOUR_MS if hours is not None else None
    return _raw_store().search_raw(
        query, source=source, start_ts=start_ts, limit=limit
    )


@mcp.tool()
def search_memories(
    query: str,
    category: str | None = None,
    limit: int = 20,
    project: str | None = None,
    start_ts: int | None = None,
    end_ts: int | None = None,
) -> list[dict[str, Any]]:
    """Search derived long-term memories and digested sessions.

    Args:
        query: Free-text query (CJK substrings supported).
        category: Optional memory category filter.
        limit: Maximum number of memories (and sessions) to return.
        project: Optional project filter for memories (category/key) and
            sessions (session project).
        start_ts: Optional inclusive start, Unix epoch milliseconds. For
            memories this bounds ``updated_ts``; for sessions it bounds the
            session ``end_ts``.
        end_ts: Optional inclusive end, Unix epoch milliseconds. For memories
            this bounds ``updated_ts``; for sessions it bounds the session
            ``start_ts``.
    """
    config = _config()
    if not config.memory_db_path.exists():
        return []
    store = MemoryStore(config.memory_db_path)
    try:
        memories = store.search_memories(
            query,
            category=category,
            limit=limit,
            project=project,
            start_ts=start_ts,
            end_ts=end_ts,
        )
        # Category only applies to long-term memories; when it is set the
        # caller wants a memory-only answer.
        if category:
            return memories
        sessions = store.search_sessions(
            query,
            limit=limit,
            project=project,
            start_ts=start_ts,
            end_ts=end_ts,
        )
    finally:
        store.close()
    return [*memories, *sessions]


@mcp.tool()
def get_behavior_stats(hours: int = 24, group_by: str = "app") -> dict[str, Any]:
    """Aggregate activity duration by app/context plus top commands and domains.

    Args:
        hours: Lookback window in hours.
        group_by: "app" or "context".
    """
    end = now_ms()
    start = end - int(hours) * HOUR_MS
    return _raw_store().get_behavior_stats(start, end, group_by=group_by)


@mcp.tool()
def get_status() -> dict[str, Any]:
    """Return raw dataset status, derived-memory counts, and runtime paths.

    Includes L1/L2 digestion cursors plus the most recent digest runs so an AI
    assistant can inspect compression and model health.
    """
    config = _config()
    memory = _memory_summary(config)
    return {
        "raw": _raw_store().get_status(),
        "memory": memory,
        "l1_cursor": memory.get("l1_cursor", memory.get("cursor", 0)),
        "l2_cursor": memory.get("l2_cursor", 0),
        "recent_digest_runs": memory.get("recent_digest_runs", []),
        "paths": {
            "data_dir": str(config.data_dir),
            "raw_db": str(config.raw_db_path),
            "memory_db": str(config.memory_db_path),
            "socket": str(config.socket_path),
        },
        "http_port": config.http_port,
    }


def main() -> None:
    """Run the MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())