from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from memex.memory_store import MemoryStore

from conftest import BASE_TS


@pytest.fixture
def store(tmp_path: Path):
    db = MemoryStore(tmp_path / "memory.db")
    try:
        yield db
    finally:
        db.close()


def test_schema_tables_and_wal(store: MemoryStore) -> None:
    names = {
        row[0]
        for row in store.connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    assert {"cursors", "sessions", "memories", "patterns"} <= names
    assert {"sessions_fts", "memories_fts"} <= names
    assert store.connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"

    session_columns = {
        row[1] for row in store.connection.execute("PRAGMA table_info(sessions)").fetchall()
    }
    assert session_columns == {
        "id",
        "start_ts",
        "end_ts",
        "title",
        "summary",
        "project",
        "people_json",
        "decisions_json",
        "open_questions_json",
        "source_event_ids_json",
        "created_ts",
    }


def test_cursor_roundtrip(store: MemoryStore) -> None:
    assert store.get_cursor("events") == 0
    store.set_cursor("events", 42, updated_ts=1234)
    assert store.get_cursor("events") == 42
    store.set_cursor("events", 99)
    assert store.get_cursor("events") == 99
    assert store.get_cursor("other") == 0


def test_insert_and_get_session(store: MemoryStore) -> None:
    session_id = store.insert_session(
        start_ts=BASE_TS,
        end_ts=BASE_TS + 600_000,
        title="Debugging memex worker",
        summary="Fixed the pytest pipeline and FTS5 search.",
        project="memex",
        people=["Alice", "Bob"],
        decisions=["Use WAL mode"],
        open_questions=["Ship phase 3?"],
        source_event_ids=[1, 2, 3],
        created_ts=BASE_TS + 600_000,
    )
    session = store.get_session(session_id)
    assert session is not None
    assert session["title"] == "Debugging memex worker"
    assert session["project"] == "memex"
    assert session["people"] == ["Alice", "Bob"]
    assert session["decisions"] == ["Use WAL mode"]
    assert session["open_questions"] == ["Ship phase 3?"]
    assert session["source_event_ids"] == [1, 2, 3]
    assert session["created_ts"] == BASE_TS + 600_000
    assert store.get_session(9999) is None

    store.insert_session(start_ts=BASE_TS + 1, end_ts=BASE_TS + 2, title="Second")
    recent = store.recent_sessions()
    assert len(recent) == 2
    assert recent[0]["title"] == "Second"


def test_search_sessions_fts(store: MemoryStore) -> None:
    store.insert_session(
        start_ts=BASE_TS,
        end_ts=BASE_TS + 1000,
        title="Debugging memex worker",
        summary="Fixed the pytest pipeline and FTS5 search.",
        project="memex",
    )
    store.insert_session(
        start_ts=BASE_TS + 2000,
        end_ts=BASE_TS + 3000,
        title="Planning launch",
        summary="Discussed the roadmap for next quarter.",
        project="launch",
    )
    store.insert_session(
        start_ts=BASE_TS + 4000,
        end_ts=BASE_TS + 5000,
        title="设计讨论",
        summary="讨论了记忆系统的设计",
        project="memex",
    )

    assert len(store.search_sessions("pytest")) == 1
    assert store.search_sessions("PYTEST")[0]["project"] == "memex"
    assert len(store.search_sessions("roadmap")) == 1
    assert len(store.search_sessions("记忆系统")) == 1
    assert store.search_sessions("memex", project="launch") == []
    assert len(store.search_sessions("memex", project="memex")) == 2
    assert len(store.search_sessions("memex", start_ts=BASE_TS + 2500)) == 1
    assert store.search_sessions("") == []
    assert store.search_sessions("----") == []


def test_session_fts_update_trigger(store: MemoryStore) -> None:
    session_id = store.insert_session(
        start_ts=BASE_TS, end_ts=BASE_TS + 1, summary="initial redis notes"
    )
    assert len(store.search_sessions("redis")) == 1
    store.connection.execute(
        "UPDATE sessions SET summary = ? WHERE id = ?", ("now about kafka", session_id)
    )
    store.connection.commit()
    assert store.search_sessions("redis") == []
    assert len(store.search_sessions("kafka")) == 1


def test_upsert_memory_merges_and_searches(store: MemoryStore) -> None:
    first_id = store.upsert_memory(
        "preference",
        "theme",
        "User prefers dark mode.",
        confidence=0.6,
        source_session_ids=[1],
        created_ts=BASE_TS,
        updated_ts=BASE_TS,
    )
    second_id = store.upsert_memory(
        "preference",
        "theme",
        "User prefers dark mode and a compact layout.",
        confidence=0.9,
        source_session_ids=[1, 2],
        updated_ts=BASE_TS + 1000,
    )
    assert second_id == first_id

    memory = store.get_memory(first_id)
    assert memory is not None
    assert memory["content"].endswith("compact layout.")
    assert memory["confidence"] == pytest.approx(0.9)
    assert memory["source_session_ids"] == [1, 2]
    assert memory["created_ts"] == BASE_TS
    assert memory["updated_ts"] == BASE_TS + 1000

    assert len(store.search_memories("compact")) == 1
    assert len(store.search_memories("compact", category="preference")) == 1
    assert store.search_memories("compact", category="project") == []

    # Auto-generated key for blank keys; second upsert with same content/key
    # updates rather than duplicating.
    auto_a = store.upsert_memory("project", "", "Memex uses SQLite WAL.")
    auto_b = store.upsert_memory("project", "", "Memex uses SQLite WAL.")
    assert auto_a == auto_b
    assert store.get_memory(auto_a)["key"].startswith("auto-")


def test_memory_cjk_and_listing(store: MemoryStore) -> None:
    store.upsert_memory("preference", "language", "用户偏好中文界面")
    store.upsert_memory("project", "memex", "Memex 是一个本地记忆系统")
    store.upsert_memory("project", "other", "Another project")

    assert len(store.search_memories("中文界面")) == 1
    assert len(store.search_memories("记忆系统")) == 1

    preferences = store.list_memories(category="preference")
    assert len(preferences) == 1
    assert preferences[0]["key"] == "language"
    assert len(store.list_memories()) == 3


def test_memory_fts_update_trigger(store: MemoryStore) -> None:
    memory_id = store.upsert_memory("note", "n1", "old alpha value")
    assert len(store.search_memories("alpha")) == 1
    store.connection.execute(
        "UPDATE memories SET content = ? WHERE id = ?", ("new beta value", memory_id)
    )
    store.connection.commit()
    assert store.search_memories("alpha") == []
    assert len(store.search_memories("beta")) == 1


def test_patterns_insert_replace_query(store: MemoryStore) -> None:
    first = store.insert_pattern(
        BASE_TS,
        BASE_TS + 86_400_000,
        "daily_activity",
        "2023-11-14",
        {"events": 10},
        created_ts=BASE_TS,
    )
    assert first > 0
    patterns = store.query_patterns()
    assert len(patterns) == 1
    assert patterns[0]["metrics"] == {"events": 10}

    replaced = store.replace_pattern(
        BASE_TS,
        BASE_TS + 86_400_000,
        "daily_activity",
        "2023-11-14",
        {"events": 12, "top_apps": [{"key": "Terminal"}]},
    )
    patterns = store.query_patterns(pattern_type="daily_activity")
    assert len(patterns) == 1
    assert patterns[0]["id"] == replaced
    assert patterns[0]["metrics"]["events"] == 12

    store.insert_pattern(
        BASE_TS + 86_400_000,
        BASE_TS + 2 * 86_400_000,
        "daily_activity",
        "2023-11-15",
        {"events": 3},
    )
    store.insert_pattern(
        BASE_TS,
        BASE_TS + 86_400_000,
        "focus",
        "2023-11-14",
        {"top_app": "Terminal"},
    )
    assert len(store.query_patterns()) == 3
    assert len(store.query_patterns(pattern_type="focus")) == 1
    assert len(store.query_patterns(start_ts=BASE_TS + 86_400_000 + 1)) == 1
    assert len(store.query_patterns(end_ts=BASE_TS + 1)) == 2

    deleted = store.delete_patterns("focus", BASE_TS, BASE_TS + 86_400_000)
    assert deleted == 1
    assert store.query_patterns(pattern_type="focus") == []


def test_counts_and_reopen(tmp_path: Path) -> None:
    path = tmp_path / "memory.db"
    store = MemoryStore(path)
    store.insert_session(start_ts=1, end_ts=2, title="x")
    store.upsert_memory("note", "k", "v")
    store.insert_pattern(1, 2, "daily_activity", "l", {})
    store.set_cursor("events", 5)
    store.close()

    reopened = MemoryStore(path)
    try:
        counts = reopened.get_counts()
        assert counts == {"sessions": 1, "memories": 1, "patterns": 1, "cursors": 1}
        assert reopened.get_cursor("events") == 5
        assert len(reopened.search_sessions("x")) == 1
        assert len(reopened.search_memories("v")) == 1
    finally:
        reopened.close()


def test_writes_are_committed_immediately(store: MemoryStore, tmp_path: Path) -> None:
    store.insert_session(start_ts=1, end_ts=2, title="visible outside")
    with sqlite3.connect(store.db_path) as other:
        count = other.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    assert count == 1