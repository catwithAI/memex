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
        }
    store = MemoryStore(config.memory_db_path)
    try:
        counts = store.get_counts()
        cursor = store.get_cursor()
    finally:
        store.close()
    return {
        "exists": True,
        "path": str(config.memory_db_path),
        "cursor": cursor,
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
) -> list[dict[str, Any]]:
    """Search derived long-term memories (preferences, projects, decisions).

    Args:
        query: Free-text query.
        category: Optional memory category filter.
        limit: Maximum number of memories to return.
    """
    config = _config()
    store = MemoryStore(config.memory_db_path)
    try:
        return store.search_memories(query, category=category, limit=limit)
    finally:
        store.close()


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
    """Return raw dataset status, derived-memory counts, and runtime paths."""
    config = _config()
    return {
        "raw": _raw_store().get_status(),
        "memory": _memory_summary(config),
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