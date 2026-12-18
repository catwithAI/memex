"""Read-only access to the daemon-owned ``raw.db``.

The store never creates or writes the database.  If the file does not exist yet
(the daemon has not run), every method returns an empty, well-formed result so
CLI/MCP consumers stay usable on a fresh machine.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence
from urllib.parse import urlparse

from .config import load_config
from .util import like_pattern, parse_json_object, sanitize_fts_query

DEFAULT_TIMELINE_LIMIT = 100
DEFAULT_SEARCH_LIMIT = 30
DEFAULT_EVENT_SCAN_LIMIT = 500
MAX_BEHAVIOR_EVENTS = 5000
TOP_BEHAVIOR_ITEMS = 10


class RawStore:
    """Read-only facade over ``raw.db`` (safe to use while the daemon writes)."""

    def __init__(self, db_path: str | Path | None = None, timeout: float = 5.0) -> None:
        self.db_path = Path(db_path) if db_path is not None else load_config().raw_db_path
        self.timeout = timeout

    # ------------------------------------------------------------------ db
    @property
    def exists(self) -> bool:
        return self.db_path.exists()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection | None]:
        """Yield a read-only connection, or ``None`` when the db is absent."""
        if not self.exists:
            yield None
            return
        uri = self.db_path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=self.timeout)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA query_only = ON")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _connect_rw(self) -> Iterator[sqlite3.Connection | None]:
        """Yield a read-write connection for retention pruning, or ``None`` if absent."""
        if not self.exists:
            yield None
            return
        conn = sqlite3.connect(str(self.db_path), timeout=self.timeout)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 5000")
            yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------- status
    def get_status(self) -> dict[str, Any]:
        """Counts and timestamp bounds for the raw dataset."""
        status: dict[str, Any] = {
            "raw_db_path": str(self.db_path),
            "exists": self.exists,
            "initialized": False,
            "events": 0,
            "spans": 0,
            "media_frames": 0,
            "media_frames_by_status": {
                "pending": 0,
                "done": 0,
                "failed": 0,
                "expired": 0,
            },
            "earliest_ts": None,
            "latest_ts": None,
        }
        with self.connect() as conn:
            if conn is None:
                return status
            try:
                status["events"] = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
                status["spans"] = int(
                    conn.execute("SELECT COUNT(*) FROM activity_spans").fetchone()[0]
                )
                status["media_frames"] = int(
                    conn.execute("SELECT COUNT(*) FROM media_frames").fetchone()[0]
                )
                status["media_frames_by_status"] = self._media_frames_by_status(conn)
                bounds = conn.execute(
                    """
                    SELECT MIN(ts), MAX(ts) FROM (
                        SELECT ts FROM events
                        UNION ALL SELECT start_ts FROM activity_spans
                        UNION ALL SELECT end_ts FROM activity_spans
                    )
                    """
                ).fetchone()
                status["initialized"] = True
                if bounds is not None:
                    status["earliest_ts"] = bounds[0]
                    status["latest_ts"] = bounds[1]
            except sqlite3.DatabaseError:
                # Existing but not yet initialized file: keep zeroed defaults.
                status["initialized"] = False
        return status

    # ----------------------------------------------------------- timeline
    def get_timeline(
        self,
        start_ts: int,
        end_ts: int,
        limit: int = DEFAULT_TIMELINE_LIMIT,
    ) -> dict[str, Any]:
        """Activity spans overlapping ``[start_ts, end_ts]`` plus summary stats."""
        limit = max(1, int(limit))
        result: dict[str, Any] = {
            "start_ts": int(start_ts),
            "end_ts": int(end_ts),
            "count": 0,
            "spans": [],
            "summary": {
                "span_count": 0,
                "total_duration_sec": 0.0,
                "active_duration_sec": 0.0,
                "idle_duration_sec": 0.0,
                "top_apps": [],
                "top_contexts": [],
            },
        }
        where, params = self._overlap_clause(start_ts, end_ts)
        with self.connect() as conn:
            if conn is None:
                return result
            try:
                rows = conn.execute(
                    f"""
                    SELECT * FROM (
                        SELECT * FROM activity_spans
                        WHERE {where}
                        ORDER BY start_ts DESC
                        LIMIT ?
                    ) ORDER BY start_ts ASC
                    """,
                    (*params, limit),
                ).fetchall()
                result["spans"] = [self._span_from_row(row) for row in rows]
                result["count"] = len(result["spans"])

                summary_row = conn.execute(
                    f"""
                    SELECT COUNT(*),
                           COALESCE(SUM(duration_sec), 0.0),
                           COALESCE(SUM(CASE WHEN is_idle = 0 THEN duration_sec ELSE 0 END), 0.0)
                    FROM activity_spans WHERE {where}
                    """,
                    params,
                ).fetchone()
                span_count, total, active = summary_row
                apps = conn.execute(
                    f"""
                    SELECT app, MAX(app_name), COALESCE(SUM(duration_sec), 0.0)
                    FROM activity_spans WHERE {where}
                    GROUP BY app ORDER BY 3 DESC LIMIT ?
                    """,
                    (*params, TOP_BEHAVIOR_ITEMS),
                ).fetchall()
                contexts = conn.execute(
                    f"""
                    SELECT context_key, COALESCE(SUM(duration_sec), 0.0)
                    FROM activity_spans WHERE {where} AND context_key != ''
                    GROUP BY context_key ORDER BY 2 DESC LIMIT ?
                    """,
                    (*params, TOP_BEHAVIOR_ITEMS),
                ).fetchall()
                result["summary"] = {
                    "span_count": int(span_count),
                    "total_duration_sec": round(float(total), 3),
                    "active_duration_sec": round(float(active), 3),
                    "idle_duration_sec": round(float(total) - float(active), 3),
                    "top_apps": [
                        {"app": app, "name": name or app, "duration_sec": round(float(dur), 3)}
                        for app, name, dur in apps
                    ],
                    "top_contexts": [
                        {"context_key": key, "duration_sec": round(float(dur), 3)}
                        for key, dur in contexts
                    ],
                }
            except sqlite3.DatabaseError:
                pass
        return result

    # ------------------------------------------------------------- search
    def search_raw(
        self,
        query: str,
        source: str | None = None,
        start_ts: int | None = None,
        end_ts: int | None = None,
        limit: int = DEFAULT_SEARCH_LIMIT,
    ) -> list[dict[str, Any]]:
        """Full-text search over events, with a graceful ``LIKE`` fallback.

        ``source="im"`` selects OCR text captured from Feishu / DingTalk /
        Slack chat screens (``screen_ocr`` events).
        """
        query = (query or "").strip()
        if not query:
            return []
        limit = max(1, int(limit))
        filters, filter_params = self._event_filters(source, start_ts, end_ts)
        match = sanitize_fts_query(query)

        with self.connect() as conn:
            if conn is None:
                return []
            if match:
                try:
                    rows = conn.execute(
                        f"""
                        SELECT e.* FROM events_fts
                        JOIN events AS e ON e.id = events_fts.rowid
                        WHERE events_fts MATCH ?{filters}
                        ORDER BY bm25(events_fts) ASC, e.ts DESC
                        LIMIT ?
                        """,
                        (match, *filter_params, limit),
                    ).fetchall()
                    if rows:
                        return [self._event_from_row(row) for row in rows]
                    # Zero FTS hits (e.g. CJK substring under the default
                    # tokenizer): retry with LIKE for substring recall.
                except sqlite3.DatabaseError:
                    pass  # no FTS table / malformed index -> LIKE fallback
            try:
                pattern = like_pattern(query)
                rows = conn.execute(
                    f"""
                    SELECT e.* FROM events AS e
                    WHERE (
                        e.text_content LIKE ? ESCAPE '\\'
                        OR e.context_key LIKE ? ESCAPE '\\'
                        OR e.app LIKE ? ESCAPE '\\'
                        OR e.event_type LIKE ? ESCAPE '\\'
                    ){filters}
                    ORDER BY e.ts DESC, e.id DESC
                    LIMIT ?
                    """,
                    (pattern, pattern, pattern, pattern, *filter_params, limit),
                ).fetchall()
            except sqlite3.DatabaseError:
                return []
        return [self._event_from_row(row) for row in rows]

    def get_events_after(
        self,
        last_event_id: int,
        limit: int = DEFAULT_EVENT_SCAN_LIMIT,
    ) -> list[dict[str, Any]]:
        """Events with ``id > last_event_id`` ordered by id, for cursor scans."""
        limit = max(1, int(limit))
        with self.connect() as conn:
            if conn is None:
                return []
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM events WHERE id > ?
                    ORDER BY id ASC LIMIT ?
                    """,
                    (int(last_event_id), limit),
                ).fetchall()
            except sqlite3.DatabaseError:
                return []
        return [self._event_from_row(row) for row in rows]

    # ------------------------------------------------------------ behavior
    def get_behavior_stats(
        self,
        start_ts: int,
        end_ts: int,
        group_by: str = "app",
    ) -> dict[str, Any]:
        """Aggregate span durations and top terminal/browser activity."""
        normalized = (group_by or "app").strip().lower()
        if normalized in ("context", "context_key", "project"):
            column = "context_key"
            normalized = "context"
        elif normalized == "app":
            column = "app"
        else:
            raise ValueError("group_by must be 'app' or 'context'")

        result: dict[str, Any] = {
            "start_ts": int(start_ts),
            "end_ts": int(end_ts),
            "group_by": normalized,
            "total_duration_sec": 0.0,
            "active_duration_sec": 0.0,
            "idle_duration_sec": 0.0,
            "span_count": 0,
            "groups": [],
            "top_commands": [],
            "top_domains": [],
        }
        where, params = self._overlap_clause(start_ts, end_ts)
        with self.connect() as conn:
            if conn is None:
                return result
            try:
                row = conn.execute(
                    f"""
                    SELECT COUNT(*),
                           COALESCE(SUM(duration_sec), 0.0),
                           COALESCE(SUM(CASE WHEN is_idle = 0 THEN duration_sec ELSE 0 END), 0.0)
                    FROM activity_spans WHERE {where}
                    """,
                    params,
                ).fetchone()
                span_count, total, active = row
                result["span_count"] = int(span_count)
                result["total_duration_sec"] = round(float(total), 3)
                result["active_duration_sec"] = round(float(active), 3)
                result["idle_duration_sec"] = round(float(total) - float(active), 3)

                name_expr = "MAX(app_name)" if column == "app" else "''"
                group_rows = conn.execute(
                    f"""
                    SELECT {column} AS key, {name_expr} AS name,
                           COALESCE(SUM(duration_sec), 0.0) AS duration,
                           COALESCE(SUM(CASE WHEN is_idle = 0 THEN duration_sec ELSE 0 END), 0.0)
                               AS active_duration,
                           COUNT(*) AS span_count
                    FROM activity_spans WHERE {where}
                    GROUP BY {column}
                    ORDER BY duration DESC
                    LIMIT ?
                    """,
                    (*params, TOP_BEHAVIOR_ITEMS),
                ).fetchall()
                total_duration = float(total) or 1.0
                result["groups"] = [
                    {
                        "key": key,
                        "name": (name or key) if column == "app" else key,
                        "duration_sec": round(float(duration), 3),
                        "active_duration_sec": round(float(active_dur), 3),
                        "span_count": int(count),
                        "share": round(float(duration) / total_duration, 4),
                    }
                    for key, name, duration, active_dur, count in group_rows
                ]
                result["top_commands"] = self._top_commands(conn, start_ts, end_ts)
                result["top_domains"] = self._top_domains(conn, start_ts, end_ts)
            except sqlite3.DatabaseError:
                pass
        return result

    def _top_commands(
        self, conn: sqlite3.Connection, start_ts: int, end_ts: int
    ) -> list[dict[str, Any]]:
        try:
            rows = conn.execute(
                """
                SELECT payload_json FROM events
                WHERE source = 'terminal' AND ts >= ? AND ts <= ?
                ORDER BY ts DESC LIMIT ?
                """,
                (int(start_ts), int(end_ts), MAX_BEHAVIOR_EVENTS),
            ).fetchall()
        except sqlite3.DatabaseError:
            return []
        counts: Counter[str] = Counter()
        for (payload_json,) in rows:
            command = str(parse_json_object(payload_json).get("command") or "").strip()
            if command:
                counts[command] += 1
        return [
            {"command": command, "count": count}
            for command, count in counts.most_common(TOP_BEHAVIOR_ITEMS)
        ]

    def _top_domains(
        self, conn: sqlite3.Connection, start_ts: int, end_ts: int
    ) -> list[dict[str, Any]]:
        try:
            rows = conn.execute(
                """
                SELECT context_key, payload_json FROM events
                WHERE source = 'browser' AND ts >= ? AND ts <= ?
                ORDER BY ts DESC LIMIT ?
                """,
                (int(start_ts), int(end_ts), MAX_BEHAVIOR_EVENTS),
            ).fetchall()
        except sqlite3.DatabaseError:
            return []
        visits: Counter[str] = Counter()
        dwell: Counter[str] = Counter()
        for context_key, payload_json in rows:
            payload = parse_json_object(payload_json)
            domain = str(payload.get("domain") or context_key or "").strip()
            if not domain:
                url = str(payload.get("url") or "")
                domain = urlparse(url).hostname or ""
            if not domain:
                continue
            visits[domain] += 1
            try:
                dwell[domain] += int(payload.get("dwell_ms") or 0)
            except (TypeError, ValueError):
                pass
        return [
            {"domain": domain, "count": visits[domain], "dwell_ms": dwell[domain]}
            for domain, _ in visits.most_common(TOP_BEHAVIOR_ITEMS)
        ]

    # -------------------------------------------------------- retention / L2
    def get_events_between(
        self,
        start_ts: int,
        end_ts: int,
        *,
        sources: Sequence[str] | None = None,
        limit: int = DEFAULT_EVENT_SCAN_LIMIT,
    ) -> list[dict[str, Any]]:
        """Return raw events within ``[start_ts, end_ts]``, chronologically."""
        limit = max(1, int(limit))
        clauses = ["ts >= ?", "ts <= ?"]
        params: list[Any] = [int(start_ts), int(end_ts)]
        clean_sources = [str(s).strip() for s in (sources or ()) if str(s).strip()]
        if clean_sources:
            placeholders = ", ".join("?" for _ in clean_sources)
            clauses.append(f"source IN ({placeholders})")
            params.extend(clean_sources)
        where_sql = " AND ".join(clauses)
        with self.connect() as conn:
            if conn is None:
                return []
            try:
                rows = conn.execute(
                    f"""
                    SELECT id, ts, source, event_type, app, context_key,
                           text_content, payload_json
                    FROM events
                    WHERE {where_sql}
                    ORDER BY ts DESC, id DESC
                    LIMIT ?
                    """,
                    (*params, limit),
                ).fetchall()
            except sqlite3.DatabaseError:
                return []
        rows.reverse()
        return [self._event_from_row(row) for row in rows]

    def prune_digested_before(
        self,
        cutoff_ts: int,
        *,
        max_event_id: int,
    ) -> dict[str, int]:
        """Delete already-digested raw data older than ``cutoff_ts``.

        Only deletes events with ``id <= max_event_id`` and ``ts < cutoff_ts``
        so undigested events are never lost.  Also prunes older ``activity_spans``
        and completed/expired ``media_frames`` before ``cutoff_ts``.
        """
        counts = {"events": 0, "spans": 0, "media_frames": 0}
        if cutoff_ts <= 0 or max_event_id <= 0 or not self.exists:
            return counts
        with self._connect_rw() as conn:
            if conn is None:
                return counts
            try:
                with conn:
                    cur = conn.execute(
                        "DELETE FROM events WHERE id <= ? AND ts < ?",
                        (int(max_event_id), int(cutoff_ts)),
                    )
                    counts["events"] = max(0, int(cur.rowcount or 0))
                    cur = conn.execute(
                        "DELETE FROM activity_spans WHERE end_ts < ?",
                        (int(cutoff_ts),),
                    )
                    counts["spans"] = max(0, int(cur.rowcount or 0))
                    cur = conn.execute(
                        "DELETE FROM media_frames WHERE ts < ? "
                        "AND (ocr_status NOT IN ('pending', 'pending_vlm') OR expired != 0)",
                        (int(cutoff_ts),),
                    )
                    counts["media_frames"] = max(0, int(cur.rowcount or 0))
            except sqlite3.DatabaseError:
                return {"events": 0, "spans": 0, "media_frames": 0}
        return counts

    def get_pending_vlm_frames(
        self,
        start_ts: int,
        end_ts: int,
        *,
        limit: int = 24,
    ) -> list[dict[str, Any]]:
        """Return ``pending_vlm`` keyframes captured within ``[start_ts, end_ts]``."""
        if not self.exists:
            return []
        with self.connect() as conn:
            if conn is None:
                return []
            try:
                rows = conn.execute(
                    "SELECT id, ts, app, window_title, phash, file_path "
                    "FROM media_frames "
                    "WHERE ocr_status = 'pending_vlm' AND ts >= ? AND ts <= ? "
                    "ORDER BY ts ASC LIMIT ?",
                    (int(start_ts), int(end_ts), max(1, int(limit))),
                ).fetchall()
            except sqlite3.DatabaseError:
                return []
        return [
            {
                "id": int(row["id"]),
                "ts": int(row["ts"]),
                "app": str(row["app"] or ""),
                "window_title": str(row["window_title"] or ""),
                "phash": str(row["phash"] or ""),
                "file_path": str(row["file_path"] or ""),
            }
            for row in rows
        ]

    def mark_vlm_frames_done(
        self,
        frame_ids: Sequence[int],
        *,
        summary: str = "",
        delete_files: bool = True,
    ) -> int:
        """Mark ``pending_vlm`` frames as processed and optionally delete their JPEGs."""
        ids = [int(fid) for fid in frame_ids if int(fid) > 0]
        if not ids or not self.exists:
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self._connect_rw() as conn:
            if conn is None:
                return 0
            try:
                paths: list[str] = []
                if delete_files:
                    rows = conn.execute(
                        f"SELECT file_path FROM media_frames WHERE id IN ({placeholders})",
                        ids,
                    ).fetchall()
                    paths = [str(row["file_path"] or "") for row in rows if row["file_path"]]
                with conn:
                    cur = conn.execute(
                        f"UPDATE media_frames SET ocr_status = 'vlm_done', "
                        f"ocr_text = CASE WHEN ocr_text = '' THEN ? ELSE ocr_text END, "
                        f"expired = CASE WHEN ? THEN 1 ELSE expired END "
                        f"WHERE id IN ({placeholders})",
                        [summary[:2000], 1 if delete_files else 0, *ids],
                    )
                    updated = max(0, int(cur.rowcount or 0))
            except sqlite3.DatabaseError:
                return 0
        if delete_files:
            for raw_path in paths:
                try:
                    Path(raw_path).unlink(missing_ok=True)
                except OSError:
                    pass
        return updated

    # ------------------------------------------------------------- helpers
    @staticmethod
    def _media_frames_by_status(conn: sqlite3.Connection) -> dict[str, int]:
        """OCR status counts, with ``expired`` tracking the boolean flag."""
        counts = {"pending": 0, "done": 0, "failed": 0, "expired": 0}
        rows = conn.execute(
            "SELECT ocr_status, COUNT(*) FROM media_frames GROUP BY ocr_status"
        ).fetchall()
        for ocr_status, count in rows:
            key = str(ocr_status or "").strip().lower()
            if key in counts:
                counts[key] += int(count)
        counts["expired"] = int(
            conn.execute(
                "SELECT COALESCE(SUM(CASE WHEN expired != 0 THEN 1 ELSE 0 END), 0) "
                "FROM media_frames"
            ).fetchone()[0]
        )
        return counts

    @staticmethod
    def _overlap_clause(start_ts: int, end_ts: int) -> tuple[str, tuple[int, int]]:
        return ("end_ts >= ? AND start_ts <= ?", (int(start_ts), int(end_ts)))

    @staticmethod
    def _event_filters(
        source: str | None, start_ts: int | None, end_ts: int | None
    ) -> tuple[str, tuple[Any, ...]]:
        clauses: list[str] = []
        params: list[Any] = []
        if source:
            clauses.append("e.source = ?")
            params.append(source)
        if start_ts is not None:
            clauses.append("e.ts >= ?")
            params.append(int(start_ts))
        if end_ts is not None:
            clauses.append("e.ts <= ?")
            params.append(int(end_ts))
        return (" AND " + " AND ".join(clauses) if clauses else "", tuple(params))

    @staticmethod
    def _event_from_row(row: sqlite3.Row) -> dict[str, Any]:
        keys: Sequence[str] = row.keys()
        payload_json = row["payload_json"] if "payload_json" in keys else "{}"
        return {
            "id": row["id"],
            "ts": row["ts"],
            "source": row["source"],
            "event_type": row["event_type"],
            "app": row["app"],
            "context_key": row["context_key"],
            "text_content": row["text_content"],
            "payload": parse_json_object(payload_json),
        }

    @staticmethod
    def _span_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "start_ts": row["start_ts"],
            "end_ts": row["end_ts"],
            "duration_sec": round(float(row["duration_sec"]), 3),
            "app": row["app"],
            "app_name": row["app_name"],
            "window_title": row["window_title"],
            "context_key": row["context_key"],
            "is_idle": bool(row["is_idle"]),
            "input_events": row["input_events"],
        }