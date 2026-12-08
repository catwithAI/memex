"""Read/write access to the Python-owned ``memory.db``.

Tables mirror ``docs/design.md`` exactly.  FTS5 indexes are added on top of
``sessions`` and ``memories`` so the MCP server can search them cheaply.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .config import load_config
from .util import (
    as_json_list,
    dump_json,
    like_pattern,
    now_ms,
    parse_json_list,
    parse_json_object,
    sanitize_fts_query,
)

DEFAULT_SEARCH_LIMIT = 20
DEFAULT_LIST_LIMIT = 50

# CJK-friendly substring detection (Han, Hiragana/Katakana, Hangul).
_CJK_RE = re.compile(
    "[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]"
)

BASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS cursors (
    name TEXT PRIMARY KEY,
    last_event_id INTEGER,
    updated_ts INTEGER
);

CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY,
    start_ts INTEGER,
    end_ts INTEGER,
    title TEXT,
    summary TEXT,
    project TEXT,
    people_json TEXT,
    decisions_json TEXT,
    open_questions_json TEXT,
    source_event_ids_json TEXT,
    created_ts INTEGER
);

CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY,
    category TEXT,
    key TEXT,
    content TEXT,
    confidence REAL,
    source_session_ids_json TEXT,
    created_ts INTEGER,
    updated_ts INTEGER
);

CREATE TABLE IF NOT EXISTS patterns (
    id INTEGER PRIMARY KEY,
    period_start_ts INTEGER,
    period_end_ts INTEGER,
    pattern_type TEXT,
    label TEXT,
    metrics_json TEXT,
    created_ts INTEGER
);

CREATE TABLE IF NOT EXISTS digest_runs (
    id INTEGER PRIMARY KEY,
    run_type TEXT NOT NULL,
    started_ts INTEGER NOT NULL,
    finished_ts INTEGER NOT NULL,
    model TEXT,
    raw_events INTEGER NOT NULL DEFAULT 0,
    raw_chars INTEGER NOT NULL DEFAULT 0,
    compacted_chars INTEGER NOT NULL DEFAULT 0,
    compression_ratio REAL NOT NULL DEFAULT 0.0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    sessions_created INTEGER NOT NULL DEFAULT 0,
    memories_affected INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ok',
    error TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_sessions_start_ts ON sessions(start_ts);
CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project);
CREATE INDEX IF NOT EXISTS idx_memories_category ON memories(category);
CREATE INDEX IF NOT EXISTS idx_memories_category_key ON memories(category, key);
CREATE INDEX IF NOT EXISTS idx_patterns_type_period
    ON patterns(pattern_type, period_start_ts, period_end_ts);
CREATE INDEX IF NOT EXISTS idx_digest_runs_type_started
    ON digest_runs(run_type, started_ts);

-- Full-text index over derived sessions.
CREATE VIRTUAL TABLE IF NOT EXISTS sessions_fts USING fts5(
    title,
    summary,
    project,
    content='sessions',
    content_rowid='id',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS sessions_ai AFTER INSERT ON sessions BEGIN
    INSERT INTO sessions_fts(rowid, title, summary, project)
    VALUES (new.id, new.title, new.summary, new.project);
END;

CREATE TRIGGER IF NOT EXISTS sessions_ad AFTER DELETE ON sessions BEGIN
    INSERT INTO sessions_fts(sessions_fts, rowid, title, summary, project)
    VALUES ('delete', old.id, old.title, old.summary, old.project);
END;

CREATE TRIGGER IF NOT EXISTS sessions_au AFTER UPDATE ON sessions BEGIN
    INSERT INTO sessions_fts(sessions_fts, rowid, title, summary, project)
    VALUES ('delete', old.id, old.title, old.summary, old.project);
    INSERT INTO sessions_fts(rowid, title, summary, project)
    VALUES (new.id, new.title, new.summary, new.project);
END;

-- Full-text index over long-term memories.
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    category,
    key,
    content,
    content='memories',
    content_rowid='id',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, category, key, content)
    VALUES (new.id, new.category, new.key, new.content);
END;

CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, category, key, content)
    VALUES ('delete', old.id, old.category, old.key, old.content);
END;

CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, category, key, content)
    VALUES ('delete', old.id, old.category, old.key, old.content);
    INSERT INTO memories_fts(rowid, category, key, content)
    VALUES (new.id, new.category, new.key, new.content);
END;
"""

# Substring index for CJK (and short ASCII) queries.  The default unicode61
# tokenizer treats a whole run of Han characters as one token, so "飞书" does
# not match "飞书会议"; trigram fixes that.  If the SQLite build lacks the
# tokenizer the store silently falls back to unicode61 + LIKE.
TRIGRAM_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS sessions_fts_trigram USING fts5(
    title,
    summary,
    project,
    content='sessions',
    content_rowid='id',
    tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS sessions_fts_trigram_ai AFTER INSERT ON sessions BEGIN
    INSERT INTO sessions_fts_trigram(rowid, title, summary, project)
    VALUES (new.id, new.title, new.summary, new.project);
END;

CREATE TRIGGER IF NOT EXISTS sessions_fts_trigram_ad AFTER DELETE ON sessions BEGIN
    INSERT INTO sessions_fts_trigram(sessions_fts_trigram, rowid, title, summary, project)
    VALUES ('delete', old.id, old.title, old.summary, old.project);
END;

CREATE TRIGGER IF NOT EXISTS sessions_fts_trigram_au AFTER UPDATE ON sessions BEGIN
    INSERT INTO sessions_fts_trigram(sessions_fts_trigram, rowid, title, summary, project)
    VALUES ('delete', old.id, old.title, old.summary, old.project);
    INSERT INTO sessions_fts_trigram(rowid, title, summary, project)
    VALUES (new.id, new.title, new.summary, new.project);
END;

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts_trigram USING fts5(
    category,
    key,
    content,
    content='memories',
    content_rowid='id',
    tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS memories_fts_trigram_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts_trigram(rowid, category, key, content)
    VALUES (new.id, new.category, new.key, new.content);
END;

CREATE TRIGGER IF NOT EXISTS memories_fts_trigram_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts_trigram(memories_fts_trigram, rowid, category, key, content)
    VALUES ('delete', old.id, old.category, old.key, old.content);
END;

CREATE TRIGGER IF NOT EXISTS memories_fts_trigram_au AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts_trigram(memories_fts_trigram, rowid, category, key, content)
    VALUES ('delete', old.id, old.category, old.key, old.content);
    INSERT INTO memories_fts_trigram(rowid, category, key, content)
    VALUES (new.id, new.category, new.key, new.content);
END;
"""

SCHEMA = BASE_SCHEMA + "\n" + TRIGRAM_SCHEMA


def _has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text or ""))


def _trigram_phrase(query: str) -> str | None:
    """Build an FTS5 phrase for the trigram index, or ``None`` if too short.

    The trigram tokenizer needs at least three characters; two-character CJK
    words (``飞书``, ``报销``) are served by the ``LIKE`` fallback instead.
    """
    text = (query or "").strip()
    if len(text) < 3:
        return None
    return '"' + text.replace('"', '""') + '"'


class MemoryStore:
    """SQLite-backed derived memory, safe for a single long-lived writer."""

    def __init__(self, db_path: str | Path | None = None, ensure_schema: bool = True) -> None:
        self.db_path = Path(db_path) if db_path is not None else load_config().memory_db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        if ensure_schema:
            self._ensure_schema()

    # ---------------------------------------------------------------- setup
    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def _ensure_schema(self) -> None:
        with self._lock:
            tables = self._table_names()
            had_fts = {"sessions_fts", "memories_fts"} <= tables
            had_trigram = {"sessions_fts_trigram", "memories_fts_trigram"} <= tables
            trigram_ok = self._supports_trigram()
            self._conn.executescript(SCHEMA if trigram_ok else BASE_SCHEMA)
            if not had_fts:
                # Index any rows that predate the FTS tables.
                self._conn.execute("INSERT INTO sessions_fts(sessions_fts) VALUES ('rebuild')")
                self._conn.execute("INSERT INTO memories_fts(memories_fts) VALUES ('rebuild')")
            if trigram_ok and not had_trigram:
                # Migration: index rows written before the trigram tables.
                self._conn.execute(
                    "INSERT INTO sessions_fts_trigram(sessions_fts_trigram) VALUES ('rebuild')"
                )
                self._conn.execute(
                    "INSERT INTO memories_fts_trigram(memories_fts_trigram) VALUES ('rebuild')"
                )
            self._conn.commit()

    def _table_names(self) -> set[str]:
        try:
            rows = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        except sqlite3.DatabaseError:
            return set()
        return {str(row[0]) for row in rows}

    def _supports_trigram(self) -> bool:
        """Probe the SQLite build for the FTS5 trigram tokenizer."""
        try:
            enabled = self._conn.execute(
                "SELECT sqlite_compileoption_used('ENABLE_FTS5')"
            ).fetchone()
            if enabled is not None and not int(enabled[0]):
                return False
        except sqlite3.DatabaseError:
            pass
        try:
            self._conn.execute(
                "CREATE VIRTUAL TABLE temp.memex_trigram_probe USING fts5(x, tokenize='trigram')"
            )
        except sqlite3.OperationalError:
            return False
        try:
            self._conn.execute("DROP TABLE temp.memex_trigram_probe")
        except sqlite3.DatabaseError:  # pragma: no cover - defensive
            pass
        return True

    def _has_trigram_tables(self) -> bool:
        return {"sessions_fts_trigram", "memories_fts_trigram"} <= self._table_names()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    def __enter__(self) -> "MemoryStore":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -------------------------------------------------------------- cursors
    def get_cursor(self, name: str = "events") -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT last_event_id FROM cursors WHERE name = ?", (name,)
            ).fetchone()
        if row is None or row["last_event_id"] is None:
            return 0
        return int(row["last_event_id"])

    def set_cursor(
        self,
        name: str,
        last_event_id: int,
        updated_ts: int | None = None,
    ) -> None:
        timestamp = now_ms() if updated_ts is None else int(updated_ts)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cursors (name, last_event_id, updated_ts)
                VALUES (?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    last_event_id = excluded.last_event_id,
                    updated_ts = excluded.updated_ts
                """,
                (name, int(last_event_id), timestamp),
            )
            self._conn.commit()

    # ------------------------------------------------------------- sessions
    def insert_session(
        self,
        start_ts: int,
        end_ts: int,
        title: str = "",
        summary: str = "",
        project: str = "",
        people: Iterable[Any] | str | None = None,
        decisions: Iterable[Any] | str | None = None,
        open_questions: Iterable[Any] | str | None = None,
        source_event_ids: Iterable[Any] | str | None = None,
        created_ts: int | None = None,
    ) -> int:
        timestamp = now_ms() if created_ts is None else int(created_ts)
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO sessions (
                    start_ts, end_ts, title, summary, project,
                    people_json, decisions_json, open_questions_json,
                    source_event_ids_json, created_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(start_ts),
                    int(end_ts),
                    title,
                    summary,
                    project,
                    as_json_list(people),
                    as_json_list(decisions),
                    as_json_list(open_questions),
                    as_json_list(source_event_ids),
                    timestamp,
                ),
            )
            self._conn.commit()
            return int(cursor.lastrowid or 0)

    def get_session(self, session_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE id = ?", (int(session_id),)
            ).fetchone()
        return self._session_from_row(row) if row is not None else None

    def recent_sessions(self, limit: int = DEFAULT_LIST_LIMIT) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sessions ORDER BY start_ts DESC, id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [self._session_from_row(row) for row in rows]

    def search_sessions(
        self,
        query: str,
        limit: int = DEFAULT_SEARCH_LIMIT,
        start_ts: int | None = None,
        end_ts: int | None = None,
        project: str | None = None,
    ) -> list[dict[str, Any]]:
        """Search sessions by full text and optional time/project filters.

        CJK substring queries and short ASCII fragments first try the trigram
        FTS index, then fall back to ``LIKE`` when it is unavailable or yields
        nothing.
        """
        query = (query or "").strip()
        if not query:
            return []
        limit = max(1, int(limit))
        clauses: list[str] = []
        params: list[Any] = []
        if start_ts is not None:
            clauses.append("s.end_ts >= ?")
            params.append(int(start_ts))
        if end_ts is not None:
            clauses.append("s.start_ts <= ?")
            params.append(int(end_ts))
        if project:
            clauses.append("s.project = ?")
            params.append(project)
        filters = " AND " + " AND ".join(clauses) if clauses else ""

        with self._lock:
            rows: list[sqlite3.Row] = []
            match = sanitize_fts_query(query)
            if match:
                try:
                    rows = self._conn.execute(
                        f"""
                        SELECT s.* FROM sessions_fts
                        JOIN sessions AS s ON s.id = sessions_fts.rowid
                        WHERE sessions_fts MATCH ?{filters}
                        ORDER BY bm25(sessions_fts) ASC, s.start_ts DESC
                        LIMIT ?
                        """,
                        (match, *params, limit),
                    ).fetchall()
                    if rows:
                        return [self._session_from_row(row) for row in rows]
                    # Zero FTS hits (e.g. CJK substring): try trigram then LIKE.
                except sqlite3.DatabaseError:
                    rows = []

            phrase = _trigram_phrase(query)
            if phrase and (_has_cjk(query) or len(query) >= 3) and self._has_trigram_tables():
                try:
                    rows = self._conn.execute(
                        f"""
                        SELECT s.* FROM sessions_fts_trigram
                        JOIN sessions AS s ON s.id = sessions_fts_trigram.rowid
                        WHERE sessions_fts_trigram MATCH ?{filters}
                        ORDER BY bm25(sessions_fts_trigram) ASC, s.start_ts DESC
                        LIMIT ?
                        """,
                        (phrase, *params, limit),
                    ).fetchall()
                    if rows:
                        return [self._session_from_row(row) for row in rows]
                except sqlite3.DatabaseError:
                    rows = []

            try:
                pattern = like_pattern(query)
                rows = self._conn.execute(
                    f"""
                    SELECT s.* FROM sessions AS s
                    WHERE (
                        s.title LIKE ? ESCAPE '\\'
                        OR s.summary LIKE ? ESCAPE '\\'
                        OR s.project LIKE ? ESCAPE '\\'
                    ){filters}
                    ORDER BY s.start_ts DESC, s.id DESC
                    LIMIT ?
                    """,
                    (pattern, pattern, pattern, *params, limit),
                ).fetchall()
            except sqlite3.DatabaseError:
                return []
        return [self._session_from_row(row) for row in rows]

    # ------------------------------------------------------------- memories
    def upsert_memory(
        self,
        category: str,
        key: str,
        content: str,
        confidence: float = 0.5,
        source_session_ids: Iterable[Any] | str | None = None,
        created_ts: int | None = None,
        updated_ts: int | None = None,
    ) -> int:
        timestamp = now_ms() if updated_ts is None else int(updated_ts)
        category = (category or "general").strip()
        key = (key or "").strip()
        if not key:
            digest = hashlib.sha1(f"{category}\x00{content}".encode("utf-8")).hexdigest()
            key = f"auto-{digest[:16]}"
        incoming_ids = parse_json_list(as_json_list(source_session_ids))

        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM memories WHERE category = ? AND key = ? ORDER BY id LIMIT 1",
                (category, key),
            ).fetchone()
            if row is not None:
                merged = parse_json_list(row["source_session_ids_json"])
                for item in incoming_ids:
                    if item not in merged:
                        merged.append(item)
                self._conn.execute(
                    """
                    UPDATE memories
                    SET content = ?, confidence = ?, source_session_ids_json = ?,
                        updated_ts = ?
                    WHERE id = ?
                    """,
                    (
                        content,
                        float(confidence),
                        dump_json(merged),
                        timestamp,
                        int(row["id"]),
                    ),
                )
                self._conn.commit()
                return int(row["id"])

            cursor = self._conn.execute(
                """
                INSERT INTO memories (
                    category, key, content, confidence,
                    source_session_ids_json, created_ts, updated_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    category,
                    key,
                    content,
                    float(confidence),
                    dump_json(incoming_ids),
                    timestamp if created_ts is None else int(created_ts),
                    timestamp,
                ),
            )
            self._conn.commit()
            return int(cursor.lastrowid or 0)

    def get_memory(self, memory_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM memories WHERE id = ?", (int(memory_id),)
            ).fetchone()
        return self._memory_from_row(row) if row is not None else None

    def list_memories(
        self, category: str | None = None, limit: int = DEFAULT_LIST_LIMIT
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM memories"
        params: list[Any] = []
        if category:
            sql += " WHERE category = ?"
            params.append(category)
        sql += " ORDER BY updated_ts DESC, id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._memory_from_row(row) for row in rows]

    def search_memories(
        self,
        query: str,
        category: str | None = None,
        limit: int = DEFAULT_SEARCH_LIMIT,
        project: str | None = None,
        start_ts: int | None = None,
        end_ts: int | None = None,
    ) -> list[dict[str, Any]]:
        """Search long-term memories by full text with optional filters.

        ``start_ts``/``end_ts`` bound ``updated_ts``; ``project`` matches the
        memory's key or category so project-scoped facts can be isolated.
        """
        query = (query or "").strip()
        if not query:
            return []
        limit = max(1, int(limit))
        clauses: list[str] = []
        params: list[Any] = []
        if category:
            clauses.append("m.category = ?")
            params.append(category)
        if project:
            clauses.append("(m.category = ? OR m.key = ?)")
            params.extend([project, project])
        if start_ts is not None:
            clauses.append("m.updated_ts >= ?")
            params.append(int(start_ts))
        if end_ts is not None:
            clauses.append("m.updated_ts <= ?")
            params.append(int(end_ts))
        filters = " AND " + " AND ".join(clauses) if clauses else ""

        with self._lock:
            rows: list[sqlite3.Row] = []
            match = sanitize_fts_query(query)
            if match:
                try:
                    rows = self._conn.execute(
                        f"""
                        SELECT m.* FROM memories_fts
                        JOIN memories AS m ON m.id = memories_fts.rowid
                        WHERE memories_fts MATCH ?{filters}
                        ORDER BY bm25(memories_fts) ASC, m.updated_ts DESC
                        LIMIT ?
                        """,
                        (match, *params, limit),
                    ).fetchall()
                    if rows:
                        return [self._memory_from_row(row) for row in rows]
                    # Zero FTS hits (e.g. CJK substring): try trigram then LIKE.
                except sqlite3.DatabaseError:
                    rows = []

            phrase = _trigram_phrase(query)
            if phrase and (_has_cjk(query) or len(query) >= 3) and self._has_trigram_tables():
                try:
                    rows = self._conn.execute(
                        f"""
                        SELECT m.* FROM memories_fts_trigram
                        JOIN memories AS m ON m.id = memories_fts_trigram.rowid
                        WHERE memories_fts_trigram MATCH ?{filters}
                        ORDER BY bm25(memories_fts_trigram) ASC, m.updated_ts DESC
                        LIMIT ?
                        """,
                        (phrase, *params, limit),
                    ).fetchall()
                    if rows:
                        return [self._memory_from_row(row) for row in rows]
                except sqlite3.DatabaseError:
                    rows = []

            try:
                pattern = like_pattern(query)
                rows = self._conn.execute(
                    f"""
                    SELECT m.* FROM memories AS m
                    WHERE (
                        m.content LIKE ? ESCAPE '\\'
                        OR m.key LIKE ? ESCAPE '\\'
                        OR m.category LIKE ? ESCAPE '\\'
                    ){filters}
                    ORDER BY m.updated_ts DESC, m.id DESC
                    LIMIT ?
                    """,
                    (pattern, pattern, pattern, *params, limit),
                ).fetchall()
            except sqlite3.DatabaseError:
                return []
        return [self._memory_from_row(row) for row in rows]

    # --------------------------------------------------------- L2 helpers
    def get_sessions_after(
        self, last_session_id: int, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Return sessions with ``id > last_session_id`` in ascending id order."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sessions WHERE id > ? ORDER BY id ASC LIMIT ?",
                (int(last_session_id), max(1, int(limit))),
            ).fetchall()
        return [self._session_from_row(row) for row in rows]

    def list_active_memories(
        self,
        categories: Sequence[str] | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """List non-deprecated memories (``confidence > 0``)."""
        clauses = ["confidence > 0"]
        params: list[Any] = []
        if categories:
            names = [str(name) for name in categories if str(name)]
            if names:
                placeholders = ", ".join("?" for _ in names)
                clauses.append(f"category IN ({placeholders})")
                params.extend(names)
        sql = (
            "SELECT * FROM memories WHERE "
            + " AND ".join(clauses)
            + " ORDER BY updated_ts DESC, id DESC LIMIT ?"
        )
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._memory_from_row(row) for row in rows]

    def deprecate_memory(self, category: str, key: str, reason: str = "") -> bool:
        """Soft-delete a memory by setting ``confidence = 0``.

        Returns ``True`` when a row was updated.  ``reason`` is accepted for
        API symmetry with the L2 prompts but is not persisted separately.
        """
        del reason  # reserved for future audit trails
        category = (category or "general").strip()
        key = (key or "").strip()
        if not key:
            return False
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE memories
                SET confidence = 0.0, updated_ts = ?
                WHERE category = ? AND key = ?
                """,
                (now_ms(), category, key),
            )
            self._conn.commit()
            return int(cursor.rowcount or 0) > 0

    def apply_memory_operations(
        self,
        ops: Sequence[Mapping[str, Any]],
        source_session_ids: Sequence[int],
    ) -> dict[str, int]:
        """Apply L2 ``add``/``upsert``/``update``/``deprecate`` operations.

        Returns per-outcome counts so the digest run can record how many
        memories were touched.
        """
        counts = {"added": 0, "updated": 0, "deprecated": 0, "skipped": 0}
        incoming_ids = parse_json_list(as_json_list(source_session_ids))

        for raw_op in ops or ():
            if not isinstance(raw_op, Mapping):
                counts["skipped"] += 1
                continue
            op_name = str(raw_op.get("op") or raw_op.get("action") or "").strip().lower()
            category = str(raw_op.get("category") or "general").strip() or "general"
            key = str(raw_op.get("key") or "").strip()
            content_raw = raw_op.get("content")
            content = None if content_raw is None else str(content_raw)
            confidence_raw = raw_op.get("confidence")
            confidence: float | None
            if confidence_raw is None:
                confidence = None
            else:
                try:
                    confidence = float(confidence_raw)
                except (TypeError, ValueError):
                    confidence = None

            if op_name == "deprecate":
                if key and self.deprecate_memory(category, key):
                    counts["deprecated"] += 1
                else:
                    counts["skipped"] += 1
                continue

            if op_name not in ("add", "upsert", "update"):
                counts["skipped"] += 1
                continue

            if not key:
                digest = hashlib.sha1(
                    f"{category}\x00{content or ''}".encode("utf-8")
                ).hexdigest()
                key = f"auto-{digest[:16]}"

            timestamp = now_ms()
            with self._lock:
                row = self._conn.execute(
                    "SELECT * FROM memories WHERE category = ? AND key = ? ORDER BY id LIMIT 1",
                    (category, key),
                ).fetchone()

                if row is not None:
                    if op_name == "add":
                        counts["skipped"] += 1
                        continue
                    merged = parse_json_list(row["source_session_ids_json"])
                    for item in incoming_ids:
                        if item not in merged:
                            merged.append(item)
                    new_content = (
                        content if content is not None else (row["content"] or "")
                    )
                    new_confidence = (
                        confidence
                        if confidence is not None
                        else (
                            float(row["confidence"])
                            if row["confidence"] is not None
                            else 0.5
                        )
                    )
                    self._conn.execute(
                        """
                        UPDATE memories
                        SET content = ?, confidence = ?, source_session_ids_json = ?,
                            updated_ts = ?
                        WHERE id = ?
                        """,
                        (
                            new_content,
                            new_confidence,
                            dump_json(merged),
                            timestamp,
                            int(row["id"]),
                        ),
                    )
                    self._conn.commit()
                    counts["updated"] += 1
                    continue

                if op_name == "update":
                    counts["skipped"] += 1
                    continue

                self._conn.execute(
                    """
                    INSERT INTO memories (
                        category, key, content, confidence,
                        source_session_ids_json, created_ts, updated_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        category,
                        key,
                        content or "",
                        0.5 if confidence is None else confidence,
                        dump_json(incoming_ids),
                        timestamp,
                        timestamp,
                    ),
                )
                self._conn.commit()
                counts["added"] += 1

        return counts

    # ---------------------------------------------------------- digest runs
    def record_digest_run(
        self,
        run_type: str,
        started_ts: int,
        finished_ts: int,
        model: str = "",
        raw_events: int = 0,
        raw_chars: int = 0,
        compacted_chars: int = 0,
        compression_ratio: float | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        sessions_created: int = 0,
        memories_affected: int = 0,
        status: str = "ok",
        error: str = "",
    ) -> int:
        """Persist one L1/L2 digest run and return its row id."""
        if compression_ratio is None:
            compression_ratio = (
                float(compacted_chars) / float(raw_chars) if int(raw_chars) > 0 else 0.0
            )
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO digest_runs (
                    run_type, started_ts, finished_ts, model, raw_events,
                    raw_chars, compacted_chars, compression_ratio,
                    prompt_tokens, completion_tokens, sessions_created,
                    memories_affected, status, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(run_type),
                    int(started_ts),
                    int(finished_ts),
                    str(model or ""),
                    int(raw_events),
                    int(raw_chars),
                    int(compacted_chars),
                    float(compression_ratio),
                    int(prompt_tokens),
                    int(completion_tokens),
                    int(sessions_created),
                    int(memories_affected),
                    str(status or "ok"),
                    str(error or ""),
                ),
            )
            self._conn.commit()
            return int(cursor.lastrowid or 0)

    def get_recent_digest_runs(
        self, limit: int = 10, run_type: str | None = None
    ) -> list[dict[str, Any]]:
        """Return recent digest runs, newest first, optionally by type."""
        sql = "SELECT * FROM digest_runs"
        params: list[Any] = []
        if run_type:
            sql += " WHERE run_type = ?"
            params.append(run_type)
        sql += " ORDER BY started_ts DESC, id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------- patterns
    def insert_pattern(
        self,
        period_start_ts: int,
        period_end_ts: int,
        pattern_type: str,
        label: str,
        metrics: dict[str, Any] | str | None = None,
        created_ts: int | None = None,
    ) -> int:
        metrics_json = (
            metrics
            if isinstance(metrics, str)
            else dump_json(metrics if metrics is not None else {})
        )
        timestamp = now_ms() if created_ts is None else int(created_ts)
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO patterns (
                    period_start_ts, period_end_ts, pattern_type, label,
                    metrics_json, created_ts
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    int(period_start_ts),
                    int(period_end_ts),
                    pattern_type,
                    label,
                    metrics_json,
                    timestamp,
                ),
            )
            self._conn.commit()
            return int(cursor.lastrowid or 0)

    def replace_pattern(
        self,
        period_start_ts: int,
        period_end_ts: int,
        pattern_type: str,
        label: str,
        metrics: dict[str, Any] | str | None = None,
    ) -> int:
        """Idempotently replace the pattern for an exact period/type."""
        with self._lock:
            self._conn.execute(
                """
                DELETE FROM patterns
                WHERE period_start_ts = ? AND period_end_ts = ?
                  AND pattern_type = ?
                """,
                (int(period_start_ts), int(period_end_ts), pattern_type),
            )
            self._conn.commit()
        return self.insert_pattern(
            period_start_ts, period_end_ts, pattern_type, label, metrics
        )

    def delete_patterns(
        self, pattern_type: str, period_start_ts: int, period_end_ts: int
    ) -> int:
        with self._lock:
            cursor = self._conn.execute(
                """
                DELETE FROM patterns
                WHERE pattern_type = ? AND period_start_ts = ? AND period_end_ts = ?
                """,
                (pattern_type, int(period_start_ts), int(period_end_ts)),
            )
            self._conn.commit()
            return int(cursor.rowcount or 0)

    def query_patterns(
        self,
        pattern_type: str | None = None,
        start_ts: int | None = None,
        end_ts: int | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if pattern_type:
            clauses.append("pattern_type = ?")
            params.append(pattern_type)
        if start_ts is not None:
            clauses.append("period_end_ts >= ?")
            params.append(int(start_ts))
        if end_ts is not None:
            clauses.append("period_start_ts <= ?")
            params.append(int(end_ts))
        sql = "SELECT * FROM patterns"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY period_start_ts DESC, id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._pattern_from_row(row) for row in rows]

    # ---------------------------------------------------------------- stats
    def get_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        with self._lock:
            for table in ("sessions", "memories", "patterns", "cursors"):
                try:
                    counts[table] = int(
                        self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    )
                except sqlite3.DatabaseError:
                    counts[table] = 0
        return counts

    # -------------------------------------------------------------- helpers
    @staticmethod
    def _session_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "start_ts": row["start_ts"],
            "end_ts": row["end_ts"],
            "title": row["title"] or "",
            "summary": row["summary"] or "",
            "project": row["project"] or "",
            "people": parse_json_list(row["people_json"]),
            "decisions": parse_json_list(row["decisions_json"]),
            "open_questions": parse_json_list(row["open_questions_json"]),
            "source_event_ids": parse_json_list(row["source_event_ids_json"]),
            "created_ts": row["created_ts"],
        }

    @staticmethod
    def _memory_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "category": row["category"] or "",
            "key": row["key"] or "",
            "content": row["content"] or "",
            "confidence": row["confidence"],
            "source_session_ids": parse_json_list(row["source_session_ids_json"]),
            "created_ts": row["created_ts"],
            "updated_ts": row["updated_ts"],
        }

    @staticmethod
    def _pattern_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "period_start_ts": row["period_start_ts"],
            "period_end_ts": row["period_end_ts"],
            "pattern_type": row["pattern_type"] or "",
            "label": row["label"] or "",
            "metrics": parse_json_object(row["metrics_json"]),
            "created_ts": row["created_ts"],
        }