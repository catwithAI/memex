from __future__ import annotations

import asyncio
import inspect
from pathlib import Path

import pytest

from memex import mcp_server
from memex.memory_store import MemoryStore

from conftest import BASE_TS


@pytest.fixture
def mcp_env(seeded_raw, monkeypatch):
    monkeypatch.setenv("MEMEX_DATA_DIR", str(seeded_raw.path.parent))
    return seeded_raw


def test_tools_are_registered() -> None:
    tools = asyncio.run(mcp_server.mcp.list_tools())
    names = {tool.name for tool in tools}
    assert {
        "get_timeline",
        "search_raw",
        "search_memories",
        "get_behavior_stats",
        "get_status",
    } <= names


def test_get_timeline(mcp_env) -> None:
    timeline = mcp_server.get_timeline(hours=100000, limit=10)
    assert timeline["count"] == 3
    assert timeline["summary"]["span_count"] == 3

    explicit = mcp_server.get_timeline(
        start_ts=BASE_TS - 1000, end_ts=BASE_TS + 2_000_000, limit=10
    )
    assert explicit["count"] == 3

    limited = mcp_server.get_timeline(hours=100000, limit=1)
    assert limited["count"] == 1
    assert limited["spans"][0]["app_name"] == "Slack"


def test_search_raw_tool(mcp_env) -> None:
    results = mcp_server.search_raw("pytest")
    assert len(results) == 1
    assert results[0]["source"] == "terminal"

    assert mcp_server.search_raw("pytest", source="browser") == []
    # Our fixture data is old; a 1-hour window should find nothing.
    assert mcp_server.search_raw("pytest", hours=1) == []
    assert mcp_server.search_raw("pytest", limit=1)[0]["payload"]["command"] == "pytest -q"


def test_get_behavior_stats_tool(mcp_env) -> None:
    stats = mcp_server.get_behavior_stats(hours=100000)
    assert stats["group_by"] == "app"
    assert stats["groups"]
    assert stats["top_commands"]

    contexts = mcp_server.get_behavior_stats(hours=100000, group_by="context")
    assert contexts["group_by"] == "context"
    assert {g["key"] for g in contexts["groups"]} >= {"memex", "github.com"}

    with pytest.raises(ValueError):
        mcp_server.get_behavior_stats(group_by="window")


def test_get_status_tool_without_memory_db(mcp_env) -> None:
    status = mcp_server.get_status()
    assert status["raw"]["events"] == 7
    assert status["raw"]["media_frames"] == 1
    assert status["raw"]["media_frames_by_status"]["pending"] == 1
    assert status["raw"]["media_frames_by_status"]["expired"] == 0
    assert status["memory"]["exists"] is False
    assert status["memory"]["sessions"] == 0
    assert status["memory"]["l2_cursor"] == 0
    assert status["memory"]["recent_digest_runs"] == []
    assert status["l1_cursor"] == 0
    assert status["l2_cursor"] == 0
    assert status["recent_digest_runs"] == []
    assert status["paths"]["raw_db"].endswith("raw.db")
    assert status["http_port"] > 0


def test_search_memories_tool(mcp_env) -> None:
    config_path = Path(mcp_env.path.parent) / "memory.db"
    store = MemoryStore(config_path)
    try:
        store.insert_session(
            start_ts=BASE_TS,
            end_ts=BASE_TS + 1000,
            title="Searchable session",
            summary="pytest findings",
        )
        store.insert_session(
            start_ts=BASE_TS + 2000,
            end_ts=BASE_TS + 3000,
            title="飞书会议纪要",
            summary="讨论了报销流程与降噪耳机采购",
            project="office",
        )
        store.upsert_memory(
            "preference", "theme", "User prefers a dark theme with compact layout."
        )
        store.upsert_memory(
            "project",
            "memex",
            "Memex stores derived memory in SQLite.",
            updated_ts=BASE_TS + 5000,
        )
        store.upsert_memory("preference", "language", "用户偏好中文界面")
    finally:
        store.close()

    assert len(mcp_server.search_memories("compact")) == 1
    assert mcp_server.search_memories("compact", category="project") == []
    assert len(mcp_server.search_memories("SQLite", category="project")) == 1
    assert mcp_server.search_memories("") == []

    # CJK memory substrings are found via the trigram/LIKE layers.
    cjk = mcp_server.search_memories("中文界面")
    assert [row["key"] for row in cjk] == ["language"]

    # Sessions are part of the derived memory graph and are searched too.
    sessions = mcp_server.search_memories("飞书")
    assert [row["title"] for row in sessions] == ["飞书会议纪要"]
    assert mcp_server.search_memories("飞书", category="preference") == []

    # Structured project / time-range filters are forwarded to the store.
    assert len(mcp_server.search_memories("SQLite", project="memex")) == 1
    assert mcp_server.search_memories("SQLite", project="other") == []
    assert len(mcp_server.search_memories("SQLite", start_ts=BASE_TS + 4000)) == 1
    assert mcp_server.search_memories("SQLite", start_ts=BASE_TS + 6000) == []
    assert len(mcp_server.search_memories("SQLite", end_ts=BASE_TS + 6000)) == 1
    assert mcp_server.search_memories("SQLite", end_ts=BASE_TS + 4000) == []
    assert len(mcp_server.search_memories("飞书", project="office")) == 1
    assert mcp_server.search_memories("飞书", project="memex") == []
    assert len(mcp_server.search_memories("飞书", start_ts=BASE_TS)) == 1
    assert mcp_server.search_memories("飞书", start_ts=BASE_TS + 5000) == []

    status = mcp_server.get_status()
    assert status["memory"]["exists"] is True
    assert status["memory"]["sessions"] == 2
    assert status["memory"]["memories"] == 3


def test_search_memories_without_memory_db_does_not_create_it(mcp_env) -> None:
    memory_path = Path(mcp_env.path.parent) / "memory.db"
    assert not memory_path.exists()

    assert mcp_server.search_memories("anything") == []
    assert not memory_path.exists()


def test_get_status_includes_digestion_health(mcp_env) -> None:
    config_path = Path(mcp_env.path.parent) / "memory.db"
    store = MemoryStore(config_path)
    try:
        store.set_cursor("events", 42)
        store.set_cursor("l2_sessions", 7)
        for index in range(4):
            store.record_digest_run(
                run_type="l1",
                started_ts=BASE_TS + index * 1000,
                finished_ts=BASE_TS + index * 1000 + 500,
                model=f"model-{index}",
                raw_events=12,
                raw_chars=1000,
                compacted_chars=250,
                compression_ratio=0.75,
                prompt_tokens=100,
                completion_tokens=20,
                sessions_created=1,
                status="ok",
            )
    finally:
        store.close()

    status = mcp_server.get_status()
    assert status["l1_cursor"] == 42
    assert status["l2_cursor"] == 7
    assert status["memory"]["cursor"] == 42
    assert status["memory"]["l2_cursor"] == 7
    assert len(status["recent_digest_runs"]) == 3
    latest = status["recent_digest_runs"][0]
    assert latest["started_ts"] == BASE_TS + 3000
    assert latest["run_type"] == "l1"
    assert latest["compression_ratio"] == 0.75
    assert latest["raw_chars"] == 1000
    assert latest["compacted_chars"] == 250
    assert latest["model"] == "model-3"
    assert status["memory"]["recent_digest_runs"] == status["recent_digest_runs"]


def test_server_constructs_stdio() -> None:
    # FastMCP defaults to stdio, which is what the memex-mcp entry point needs.
    signature = inspect.signature(mcp_server.mcp.run)
    assert signature.parameters["transport"].default == "stdio"
    assert callable(mcp_server.main)