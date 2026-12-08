from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from memex.raw_store import RawStore

from conftest import BASE_TS, DAY_MS

WINDOW_END = BASE_TS + 2_000_000


def test_missing_db_is_graceful(tmp_path: Path) -> None:
    store = RawStore(tmp_path / "does-not-exist.db")
    status = store.get_status()
    assert status["exists"] is False
    assert status["initialized"] is False
    assert status["events"] == 0
    assert status["media_frames"] == 0
    assert status["media_frames_by_status"] == {
        "pending": 0,
        "done": 0,
        "failed": 0,
        "expired": 0,
    }
    assert status["earliest_ts"] is None
    assert store.get_timeline(BASE_TS, WINDOW_END)["spans"] == []
    assert store.search_raw("git") == []
    assert store.get_events_after(0) == []
    assert store.get_behavior_stats(BASE_TS, WINDOW_END)["groups"] == []


def test_status_media_frames_by_status_empty(raw_db) -> None:
    store = RawStore(raw_db.path)
    status = store.get_status()
    assert status["initialized"] is True
    assert status["media_frames"] == 0
    assert status["media_frames_by_status"] == {
        "pending": 0,
        "done": 0,
        "failed": 0,
        "expired": 0,
    }


def test_status_media_frames_by_status(seeded_raw) -> None:
    seeded_raw.add_media(BASE_TS, ocr_status="done")
    seeded_raw.add_media(BASE_TS + 1000, ocr_status="failed")
    seeded_raw.add_media(BASE_TS + 2000, ocr_status="pending", expired=1)

    status = RawStore(seeded_raw.path).get_status()
    # The integer total stays intact for backward compatibility.
    assert status["media_frames"] == 4
    assert status["media_frames_by_status"] == {
        "pending": 2,
        "done": 1,
        "failed": 1,
        "expired": 1,
    }


def test_status_counts(seeded_raw) -> None:
    store = RawStore(seeded_raw.path)
    status = store.get_status()
    assert status["exists"] is True
    assert status["initialized"] is True
    assert status["events"] == 7
    assert status["spans"] == 3
    assert status["media_frames"] == 1
    assert status["earliest_ts"] == BASE_TS
    assert status["latest_ts"] == BASE_TS + DAY_MS + 3_600_000


def test_connection_is_read_only(seeded_raw) -> None:
    store = RawStore(seeded_raw.path)
    with store.connect() as conn:
        assert conn is not None
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            conn.execute(
                "INSERT INTO events (ts, source, event_type, payload_json) "
                "VALUES (1, 'terminal', 'cmd_exec', '{}')"
            )


def test_timeline_and_summary(seeded_raw) -> None:
    store = RawStore(seeded_raw.path)
    timeline = store.get_timeline(BASE_TS - 1000, WINDOW_END)
    assert timeline["count"] == 3
    assert [s["app_name"] for s in timeline["spans"]] == ["Terminal", "Chrome", "Slack"]
    assert timeline["spans"][0]["is_idle"] is False
    assert timeline["spans"][2]["is_idle"] is True

    summary = timeline["summary"]
    assert summary["span_count"] == 3
    assert summary["total_duration_sec"] == pytest.approx(1200.0)
    assert summary["active_duration_sec"] == pytest.approx(900.0)
    assert summary["idle_duration_sec"] == pytest.approx(300.0)
    assert summary["top_apps"][0] == {
        "app": "com.apple.Terminal",
        "name": "Terminal",
        "duration_sec": 600.0,
    }
    contexts = {c["context_key"]: c["duration_sec"] for c in summary["top_contexts"]}
    assert contexts["memex"] == pytest.approx(600.0)
    assert contexts["github.com"] == pytest.approx(300.0)


def test_timeline_limit_keeps_latest_then_sorts_chronologically(seeded_raw) -> None:
    store = RawStore(seeded_raw.path)
    timeline = store.get_timeline(BASE_TS - 1000, WINDOW_END, limit=2)
    assert timeline["count"] == 2
    assert [s["app_name"] for s in timeline["spans"]] == ["Chrome", "Slack"]
    starts = [s["start_ts"] for s in timeline["spans"]]
    assert starts == sorted(starts)
    # Summary still reflects the whole window, not just the returned page.
    assert timeline["summary"]["span_count"] == 3


def test_search_fts_basic(seeded_raw) -> None:
    store = RawStore(seeded_raw.path)
    results = store.search_raw("pytest")
    assert len(results) == 1
    assert results[0]["source"] == "terminal"
    assert results[0]["payload"]["command"] == "pytest -q"
    assert results[0]["payload"]["git_repo"] == "memex"

    # Case-insensitive matching.
    assert len(store.search_raw("PYTEST")) == 1

    # Query terms are AND-ed.
    assert store.search_raw("pytest git") == []


def test_search_filters(seeded_raw) -> None:
    store = RawStore(seeded_raw.path)
    terminal = store.search_raw("memex", source="terminal")
    assert {r["source"] for r in terminal} == {"terminal"}
    browser = store.search_raw("memex", source="browser")
    assert len(browser) == 1
    assert browser[0]["context_key"] == "github.com"

    windowed = store.search_raw("memex", start_ts=BASE_TS, end_ts=BASE_TS + 1000)
    assert len(windowed) == 1
    assert windowed[0]["payload"]["command"] == "git status"

    assert store.search_raw("pytest", start_ts=BASE_TS + 120_000) == []


def test_search_im_screen_ocr(seeded_raw) -> None:
    seeded_raw.add_event(
        BASE_TS + 10_000,
        "im",
        "screen_ocr",
        app="com.electron.lark",
        context_key="feishu",
        text_content="Feishu deploy standup notes",
        payload={"platform": "feishu", "window_title": "Feishu - Release"},
    )
    seeded_raw.add_event(
        BASE_TS + 20_000,
        "im",
        "screen_ocr",
        app="com.alibaba.DingTalkMac",
        context_key="dingtalk",
        text_content="DingTalk deploy approval request",
        payload={"platform": "dingtalk", "window_title": "DingTalk - Release"},
    )
    seeded_raw.add_event(
        BASE_TS + 30_000,
        "im",
        "screen_ocr",
        app="com.tinyspeck.slackmacgap",
        context_key="slack",
        text_content="Slack deploy channel update",
        payload={"platform": "slack", "window_title": "Slack - #release"},
    )

    store = RawStore(seeded_raw.path)
    results = store.search_raw("deploy", source="im")
    assert len(results) == 3
    assert {r["source"] for r in results} == {"im"}
    assert {r["event_type"] for r in results} == {"screen_ocr"}
    assert {r["payload"]["platform"] for r in results} == {
        "feishu",
        "dingtalk",
        "slack",
    }
    assert len(store.search_raw("deploy")) == 3
    assert store.search_raw("deploy", source="terminal") == []


def test_search_sanitizes_operators_and_falls_back(seeded_raw) -> None:
    store = RawStore(seeded_raw.path)
    # Quotes / OR / NEAR / * must not raise FTS syntax errors.
    results = store.search_raw('C++ "quoted" OR NEAR *')
    assert any('C++' in r["text_content"] for r in results)

    # No word characters -> LIKE fallback instead of FTS.
    fallback = store.search_raw("++")
    assert any('C++' in r["text_content"] for r in fallback)

    assert store.search_raw("%%%") == []
    # No word characters and no FTS match: LIKE fallback finds the literal "*".
    assert [r["id"] for r in store.search_raw("*")] == [6]
    assert store.search_raw("") == []
    assert store.search_raw("   ") == []


def test_search_falls_back_to_like_when_fts_missing(tmp_path: Path, schema_sql: str) -> None:
    path = tmp_path / "no-fts.db"
    conn = sqlite3.connect(path)
    try:
        conn.executescript(schema_sql)
        for trigger in ("events_ai", "events_ad", "events_au"):
            conn.execute(f"DROP TRIGGER {trigger}")
        conn.execute("DROP TABLE events_fts")
        conn.execute(
            """
            INSERT INTO events (ts, source, event_type, app, context_key, text_content, payload_json)
            VALUES (?, 'terminal', 'cmd_exec', 'zsh', 'memex', 'pytest -q', '{}')
            """,
            (BASE_TS,),
        )
        conn.commit()
    finally:
        conn.close()

    store = RawStore(path)
    results = store.search_raw("pytest")
    assert len(results) == 1
    assert results[0]["text_content"] == "pytest -q"


def test_get_events_after_cursor(seeded_raw) -> None:
    store = RawStore(seeded_raw.path)
    events = store.get_events_after(0, limit=3)
    assert [e["id"] for e in events] == [1, 2, 3]

    rest = store.get_events_after(5)
    assert [e["id"] for e in rest] == [6, 7]
    assert rest[0]["ts"] == BASE_TS + 300_000

    assert store.get_events_after(999) == []


def test_behavior_stats_by_app(seeded_raw) -> None:
    store = RawStore(seeded_raw.path)
    stats = store.get_behavior_stats(BASE_TS - 1000, WINDOW_END, group_by="app")
    assert stats["group_by"] == "app"
    assert stats["span_count"] == 3
    assert stats["total_duration_sec"] == pytest.approx(1200.0)
    assert stats["active_duration_sec"] == pytest.approx(900.0)
    assert stats["idle_duration_sec"] == pytest.approx(300.0)

    groups = {g["key"]: g for g in stats["groups"]}
    assert groups["com.apple.Terminal"]["duration_sec"] == pytest.approx(600.0)
    assert groups["com.apple.Terminal"]["name"] == "Terminal"
    assert groups["com.google.Chrome"]["duration_sec"] == pytest.approx(300.0)
    assert groups["com.tinyspeck.slackmacgap"]["active_duration_sec"] == pytest.approx(0.0)
    assert groups["com.apple.Terminal"]["share"] == pytest.approx(0.5)

    commands = {c["command"]: c["count"] for c in stats["top_commands"]}
    assert commands["git status"] == 1
    assert commands["pytest -q"] == 1
    assert commands['echo C++ "quoted" OR NEAR * trailing'] == 1

    domains = {d["domain"]: d for d in stats["top_domains"]}
    assert domains["github.com"]["count"] == 1
    assert domains["github.com"]["dwell_ms"] == 15_000


def test_behavior_stats_by_context(seeded_raw) -> None:
    store = RawStore(seeded_raw.path)
    stats = store.get_behavior_stats(BASE_TS - 1000, WINDOW_END, group_by="context")
    assert stats["group_by"] == "context"
    groups = {g["key"]: g for g in stats["groups"]}
    assert groups["memex"]["duration_sec"] == pytest.approx(600.0)
    assert groups["github.com"]["duration_sec"] == pytest.approx(300.0)
    assert groups["acme"]["duration_sec"] == pytest.approx(300.0)
    for group in stats["groups"]:
        assert group["name"] == group["key"]


def test_behavior_stats_rejects_unknown_grouping(seeded_raw) -> None:
    store = RawStore(seeded_raw.path)
    with pytest.raises(ValueError):
        store.get_behavior_stats(BASE_TS, WINDOW_END, group_by="window")


def test_behavior_stats_empty_window(seeded_raw) -> None:
    store = RawStore(seeded_raw.path)
    stats = store.get_behavior_stats(BASE_TS + 10 * DAY_MS, BASE_TS + 11 * DAY_MS)
    assert stats["span_count"] == 0
    assert stats["groups"] == []
    assert stats["top_commands"] == []
    assert stats["top_domains"] == []