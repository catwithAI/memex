"""Shared pytest fixtures: temp raw.db built from the real docs/schema.sql."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = REPO_ROOT / "docs" / "schema.sql"

BASE_TS = 1_700_000_000_000  # 2023-11-14T22:13:20Z
DAY_MS = 24 * 60 * 60 * 1000


class RawDB:
    """Small writable helper standing in for the Swift daemon."""

    def __init__(self, path: Path, conn: sqlite3.Connection) -> None:
        self.path = path
        self.conn = conn

    def add_event(
        self,
        ts: int,
        source: str,
        event_type: str,
        *,
        app: str = "",
        context_key: str = "",
        text_content: str = "",
        payload: dict[str, Any] | None = None,
    ) -> int:
        cursor = self.conn.execute(
            """
            INSERT INTO events (ts, source, event_type, app, context_key, text_content, payload_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(ts),
                source,
                event_type,
                app,
                context_key,
                text_content,
                json.dumps(payload or {}, ensure_ascii=False),
            ),
        )
        self.conn.commit()
        return int(cursor.lastrowid or 0)

    def add_span(
        self,
        start_ts: int,
        end_ts: int,
        *,
        app: str = "com.apple.Terminal",
        app_name: str = "Terminal",
        window_title: str = "",
        context_key: str = "",
        is_idle: bool = False,
        input_events: int = 0,
    ) -> int:
        duration = (int(end_ts) - int(start_ts)) / 1000.0
        cursor = self.conn.execute(
            """
            INSERT INTO activity_spans (
                start_ts, end_ts, duration_sec, app, app_name,
                window_title, context_key, is_idle, input_events
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(start_ts),
                int(end_ts),
                duration,
                app,
                app_name,
                window_title,
                context_key,
                int(is_idle),
                int(input_events),
            ),
        )
        self.conn.commit()
        return int(cursor.lastrowid or 0)

    def add_media(self, ts: int, app: str = "com.electron.lark", **kwargs: Any) -> int:
        cursor = self.conn.execute(
            """
            INSERT INTO media_frames (
                ts, app, window_title, phash, file_path, ocr_text, ocr_status, expired
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(ts),
                app,
                kwargs.get("window_title", "Feishu"),
                kwargs.get("phash", "abc"),
                kwargs.get("file_path", "/tmp/frame.webp"),
                kwargs.get("ocr_text", ""),
                kwargs.get("ocr_status", "pending"),
                int(kwargs.get("expired", 0)),
            ),
        )
        self.conn.commit()
        return int(cursor.lastrowid or 0)


@pytest.fixture(scope="session")
def schema_sql() -> str:
    return SCHEMA_PATH.read_text(encoding="utf-8")


@pytest.fixture
def raw_db(tmp_path: Path, schema_sql: str) -> Any:
    path = tmp_path / "raw.db"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(schema_sql)
    conn.commit()
    db = RawDB(path, conn)
    try:
        yield db
    finally:
        conn.close()


def seed_standard(db: RawDB) -> None:
    """Mirror a realistic mix of terminal/browser/clipboard/macOS activity."""
    db.add_event(
        BASE_TS,
        "terminal",
        "cmd_exec",
        app="zsh",
        context_key="memex",
        text_content="git status [cwd=/Users/thoma/self_codes/memex branch=main exit=0]",
        payload={
            "command": "git status",
            "cwd": "/Users/thoma/self_codes/memex",
            "git_repo": "memex",
            "git_branch": "main",
            "exit_code": 0,
            "duration_ms": 42,
        },
    )
    db.add_event(
        BASE_TS + 60_000,
        "terminal",
        "cmd_exec",
        app="zsh",
        context_key="memex",
        text_content="pytest -q [cwd=/Users/thoma/self_codes/memex branch=main exit=0]",
        payload={
            "command": "pytest -q",
            "cwd": "/Users/thoma/self_codes/memex",
            "git_repo": "memex",
            "git_branch": "main",
            "exit_code": 0,
            "duration_ms": 1200,
        },
    )
    db.add_event(
        BASE_TS + 120_000,
        "browser",
        "page_visit",
        app="com.google.Chrome",
        context_key="github.com",
        text_content="memex repository - GitHub https://github.com/acme/memex",
        payload={
            "url": "https://github.com/acme/memex",
            "title": "memex repository",
            "domain": "github.com",
            "dwell_ms": 15_000,
        },
    )
    db.add_event(
        BASE_TS + 180_000,
        "clipboard",
        "clipboard_copy",
        app="com.google.Chrome",
        context_key="github.com",
        text_content="copied quote about FTS5 ranking",
        payload={"length": 33, "frontmost_app": "Chrome", "truncated": False},
    )
    db.add_event(
        BASE_TS + 240_000,
        "system",
        "app_focus",
        app="com.microsoft.VSCode",
        context_key="memex",
        text_content="memex — worker.py",
        payload={"app_name": "Code", "window_title": "memex — worker.py"},
    )
    db.add_event(
        BASE_TS + 300_000,
        "terminal",
        "cmd_exec",
        app="zsh",
        context_key="memex",
        text_content='echo C++ "quoted" OR NEAR * trailing',
        payload={"command": 'echo C++ "quoted" OR NEAR * trailing', "git_repo": "memex"},
    )
    db.add_event(
        BASE_TS + DAY_MS + 3_600_000,
        "terminal",
        "cmd_exec",
        app="zsh",
        context_key="memex",
        text_content="uv sync [cwd=/Users/thoma/self_codes/memex branch=main exit=0]",
        payload={
            "command": "uv sync",
            "cwd": "/Users/thoma/self_codes/memex",
            "git_repo": "memex",
            "git_branch": "main",
            "exit_code": 0,
        },
    )

    db.add_span(BASE_TS, BASE_TS + 600_000, context_key="memex", window_title="memex — zsh")
    db.add_span(
        BASE_TS + 600_000,
        BASE_TS + 900_000,
        app="com.google.Chrome",
        app_name="Chrome",
        context_key="github.com",
        window_title="memex repository",
    )
    db.add_span(
        BASE_TS + 900_000,
        BASE_TS + 1_200_000,
        app="com.tinyspeck.slackmacgap",
        app_name="Slack",
        window_title="General",
        context_key="acme",
        is_idle=True,
    )
    db.add_media(BASE_TS + 120_000)


@pytest.fixture
def seeded_raw(raw_db: RawDB) -> RawDB:
    seed_standard(raw_db)
    return raw_db