from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from memex.memory_store import BASE_SCHEMA, MemoryStore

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
    assert {"sessions_fts_trigram", "memories_fts_trigram"} <= names
    assert "digest_runs" in names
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


# --------------------------------------------------------- CJK / trigram search
def test_cjk_substring_session_search(store: MemoryStore) -> None:
    store.insert_session(
        start_ts=BASE_TS,
        end_ts=BASE_TS + 1000,
        title="飞书会议纪要",
        summary="讨论了报销流程与降噪耳机采购",
        project="office",
    )
    store.insert_session(
        start_ts=BASE_TS + 2000,
        end_ts=BASE_TS + 3000,
        title="Debugging pytest",
        summary="Fixed the FTS pipeline",
        project="memex",
    )

    # Two-character CJK words cannot use the trigram tokenizer; LIKE covers them.
    assert [row["title"] for row in store.search_sessions("飞书")] == ["飞书会议纪要"]
    assert [row["title"] for row in store.search_sessions("报销")] == ["飞书会议纪要"]
    assert [row["title"] for row in store.search_sessions("降噪")] == ["飞书会议纪要"]
    # Three-plus character CJK substrings go through the trigram index.
    assert [row["title"] for row in store.search_sessions("会议纪要")] == ["飞书会议纪要"]
    assert [row["title"] for row in store.search_sessions("报销流程")] == ["飞书会议纪要"]
    # Short ASCII substrings inside a larger token also work.
    assert [row["title"] for row in store.search_sessions("ytes")] == ["Debugging pytest"]
    assert store.search_sessions("飞书", project="memex") == []


def test_cjk_substring_memory_search(store: MemoryStore) -> None:
    store.upsert_memory("project", "feishu", "飞书文档更新与报销审批")
    store.upsert_memory("preference", "audio", "降噪耳机偏好")

    assert [row["key"] for row in store.search_memories("飞书")] == ["feishu"]
    assert [row["key"] for row in store.search_memories("文档更新")] == ["feishu"]
    assert [row["key"] for row in store.search_memories("报销")] == ["feishu"]
    assert [row["key"] for row in store.search_memories("降噪")] == ["audio"]
    assert store.search_memories("飞书", category="preference") == []


def test_search_sessions_time_window_filters(store: MemoryStore) -> None:
    store.insert_session(
        start_ts=BASE_TS,
        end_ts=BASE_TS + 1000,
        title="early pytest run",
    )
    store.insert_session(
        start_ts=BASE_TS + 10_000,
        end_ts=BASE_TS + 11_000,
        title="late pytest run",
    )
    assert len(store.search_sessions("pytest")) == 2
    assert len(store.search_sessions("pytest", start_ts=BASE_TS + 5000)) == 1
    assert len(store.search_sessions("pytest", end_ts=BASE_TS + 5000)) == 1
    assert len(store.search_sessions("pytest", end_ts=BASE_TS - 1)) == 0


def test_search_memories_time_and_project_filters(store: MemoryStore) -> None:
    store.upsert_memory(
        "project", "alpha", "Alpha roadmap", updated_ts=BASE_TS
    )
    store.upsert_memory(
        "project", "beta", "Beta roadmap", updated_ts=BASE_TS + 10_000
    )
    store.upsert_memory(
        "preference", "language", "Roadmap Chinese UI", updated_ts=BASE_TS + 20_000
    )

    assert len(store.search_memories("roadmap")) == 3
    assert [row["key"] for row in store.search_memories("roadmap", project="alpha")] == [
        "alpha"
    ]
    assert [
        row["key"] for row in store.search_memories("roadmap", start_ts=BASE_TS + 5000)
    ] == ["beta", "language"]
    assert [
        row["key"] for row in store.search_memories("roadmap", end_ts=BASE_TS + 5000)
    ] == ["alpha"]
    assert [
        row["key"]
        for row in store.search_memories(
            "roadmap", category="project", start_ts=BASE_TS + 1
        )
    ] == ["beta"]
    assert store.search_memories("roadmap", category="preference", project="alpha") == []


def test_trigram_index_backfills_existing_rows(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.executescript(BASE_SCHEMA)
    conn.execute(
        """
        INSERT INTO sessions (start_ts, end_ts, title, summary, project, created_ts)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (BASE_TS, BASE_TS + 1000, "飞书会议纪要", "讨论报销流程", "office", BASE_TS),
    )
    conn.execute(
        """
        INSERT INTO memories (
            category, key, content, confidence, source_session_ids_json,
            created_ts, updated_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("project", "feishu", "飞书文档同步", 0.8, "[]", BASE_TS, BASE_TS),
    )
    conn.commit()
    conn.close()

    store = MemoryStore(path)
    try:
        tables = {
            row[0]
            for row in store.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert {"sessions_fts_trigram", "memories_fts_trigram"} <= tables
        assert len(store.search_sessions("会议纪要")) == 1
        assert len(store.search_sessions("报销")) == 1
        assert len(store.search_memories("文档同步")) == 1
    finally:
        store.close()


def test_missing_trigram_tables_fall_back_to_like(store: MemoryStore) -> None:
    store.insert_session(
        start_ts=BASE_TS,
        end_ts=BASE_TS + 1000,
        title="飞书会议纪要",
    )
    # Simulate a SQLite build without the trigram tokenizer.
    store.connection.execute("DROP TABLE sessions_fts_trigram")
    store.connection.commit()
    assert store._has_trigram_tables() is False
    assert [row["title"] for row in store.search_sessions("飞书")] == ["飞书会议纪要"]
    assert [
        row["title"] for row in store.search_sessions("会议纪要")
    ] == ["飞书会议纪要"]


# ------------------------------------------------------------- digest runs
def test_record_and_list_digest_runs(store: MemoryStore) -> None:
    first = store.record_digest_run(
        "l1",
        BASE_TS,
        BASE_TS + 1000,
        model="model-l1",
        raw_events=10,
        raw_chars=1000,
        compacted_chars=250,
        prompt_tokens=100,
        completion_tokens=20,
        sessions_created=3,
        memories_affected=4,
    )
    second = store.record_digest_run(
        "l2",
        BASE_TS + 2000,
        BASE_TS + 3000,
        model="model-l2",
        status="error",
        error="boom",
    )

    runs = store.get_recent_digest_runs()
    assert [run["id"] for run in runs] == [second, first]
    latest = runs[0]
    assert latest["run_type"] == "l2"
    assert latest["status"] == "error"
    assert latest["error"] == "boom"
    assert latest["compression_ratio"] == 0.0

    l1 = runs[1]
    assert l1["model"] == "model-l1"
    assert l1["raw_events"] == 10
    assert l1["raw_chars"] == 1000
    assert l1["compacted_chars"] == 250
    assert l1["compression_ratio"] == pytest.approx(0.25)
    assert l1["prompt_tokens"] == 100
    assert l1["completion_tokens"] == 20
    assert l1["sessions_created"] == 3
    assert l1["memories_affected"] == 4
    assert l1["status"] == "ok"

    assert [run["id"] for run in store.get_recent_digest_runs(run_type="l1")] == [first]
    assert store.get_recent_digest_runs(limit=1) == [latest]


def test_record_digest_run_explicit_ratio(store: MemoryStore) -> None:
    run_id = store.record_digest_run(
        "l1",
        BASE_TS,
        BASE_TS + 1,
        raw_chars=100,
        compacted_chars=50,
        compression_ratio=0.75,
    )
    run = store.get_recent_digest_runs(limit=1)[0]
    assert run["id"] == run_id
    assert run["compression_ratio"] == pytest.approx(0.75)


# ------------------------------------------------------------- L2 helpers
def test_get_sessions_after(store: MemoryStore) -> None:
    first = store.insert_session(start_ts=1, end_ts=2, title="one")
    second = store.insert_session(start_ts=3, end_ts=4, title="two")
    third = store.insert_session(start_ts=5, end_ts=6, title="three")

    assert [row["id"] for row in store.get_sessions_after(first)] == [second, third]
    assert [row["id"] for row in store.get_sessions_after(first, limit=1)] == [second]
    assert store.get_sessions_after(third) == []


def test_list_active_memories_excludes_deprecated(store: MemoryStore) -> None:
    store.upsert_memory("preference", "theme", "dark", confidence=0.6)
    store.upsert_memory("project", "memex", "local first", confidence=0.9)
    store.upsert_memory("note", "dead", "obsolete", confidence=0.0)

    active = store.list_active_memories()
    assert {row["key"] for row in active} == {"theme", "memex"}

    preferences = store.list_active_memories(categories=["preference"])
    assert [row["key"] for row in preferences] == ["theme"]
    assert store.list_active_memories(limit=1)[0]["key"] in {"theme", "memex"}


def test_deprecate_memory(store: MemoryStore) -> None:
    memory_id = store.upsert_memory(
        "note", "old", "stale fact", confidence=0.7, updated_ts=BASE_TS
    )
    assert store.deprecate_memory("note", "old", reason="superseded") is True
    memory = store.get_memory(memory_id)
    assert memory is not None
    assert memory["confidence"] == 0.0
    assert memory["updated_ts"] > BASE_TS
    # Idempotent: the row still exists, so deprecating it again succeeds.
    assert store.deprecate_memory("note", "old") is True
    assert store.deprecate_memory("note", "missing") is False
    assert store.deprecate_memory("note", "") is False


def test_apply_memory_operations(store: MemoryStore) -> None:
    store.upsert_memory(
        "preference",
        "theme",
        "old theme",
        confidence=0.4,
        source_session_ids=[1],
        updated_ts=BASE_TS,
    )

    ops = [
        {"op": "add", "category": "project", "key": "memex", "content": "Memex memory", "confidence": 0.8},
        {"op": "add", "category": "project", "key": "memex", "content": "duplicate"},
        {"op": "upsert", "category": "preference", "key": "theme", "content": "new theme", "confidence": 0.9},
        {"op": "upsert", "category": "project", "key": "newproj", "content": "New project"},
        {"op": "update", "category": "preference", "key": "theme", "content": "updated again"},
        {"op": "update", "category": "project", "key": "missing", "content": "nope"},
        {"op": "deprecate", "category": "preference", "key": "theme"},
        {"op": "deprecate", "category": "project", "key": "missing"},
        {"op": "frobnicate", "category": "x", "key": "y"},
        "not-a-mapping",
    ]
    counts = store.apply_memory_operations(ops, [7, 8])
    assert counts == {"added": 2, "updated": 2, "deprecated": 1, "skipped": 5}

    memex = store.search_memories("Memex memory")[0]
    assert memex["category"] == "project"
    assert memex["key"] == "memex"
    assert memex["source_session_ids"] == [7, 8]

    theme = store.search_memories("updated again")[0]
    assert theme["confidence"] == 0.0
    assert theme["source_session_ids"] == [1, 7, 8]

    newproj = store.search_memories("New project")[0]
    assert newproj["confidence"] == pytest.approx(0.5)
    assert newproj["source_session_ids"] == [7, 8]

    assert store.apply_memory_operations([], []) == {
        "added": 0,
        "updated": 0,
        "deprecated": 0,
        "skipped": 0,
    }