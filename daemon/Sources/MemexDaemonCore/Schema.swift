import Foundation

/// Exact `raw.db` schema from `docs/schema.sql`.
///
/// The schema is embedded as a Swift string so the daemon can bootstrap the
/// database without shipping a resource bundle next to the executable.
public enum Schema {
    public static let sql = """
    -- Memex raw.db schema (Single Writer: memex-daemon)
    -- Pragmas expected on every connection:
    --   PRAGMA journal_mode = WAL;
    --   PRAGMA synchronous = NORMAL;
    --   PRAGMA foreign_keys = ON;
    --   PRAGMA busy_timeout = 5000;

    CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );

    INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', '1');

    -- 1. Unified append-only raw event stream
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,                 -- Unix epoch in milliseconds
        source TEXT NOT NULL,                -- 'system' | 'terminal' | 'browser' | 'feishu' | 'clipboard'
        event_type TEXT NOT NULL,            -- e.g. 'app_focus', 'cmd_exec', 'page_visit', 'page_content', 'clipboard_copy', 'activity_heartbeat', 'screen_ocr', 'input_text'
        app TEXT NOT NULL DEFAULT '',        -- bundle id or app name (e.g. 'com.apple.Terminal', 'com.google.Chrome', 'com.electron.lark')
        context_key TEXT NOT NULL DEFAULT '',-- grouping key: domain, git repo, cwd, or window/chat title
        text_content TEXT NOT NULL DEFAULT '',-- plain searchable text extracted for FTS5
        payload_json TEXT NOT NULL           -- structured JSON details
    );

    CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
    CREATE INDEX IF NOT EXISTS idx_events_source_ts ON events(source, ts);
    CREATE INDEX IF NOT EXISTS idx_events_context_ts ON events(context_key, ts);

    -- FTS5 full-text search index over events
    CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
        source,
        event_type,
        app,
        context_key,
        text_content,
        content='events',
        content_rowid='id',
        tokenize='unicode61'
    );

    CREATE TRIGGER IF NOT EXISTS events_ai AFTER INSERT ON events BEGIN
        INSERT INTO events_fts(rowid, source, event_type, app, context_key, text_content)
        VALUES (new.id, new.source, new.event_type, new.app, new.context_key, new.text_content);
    END;

    CREATE TRIGGER IF NOT EXISTS events_ad AFTER DELETE ON events BEGIN
        INSERT INTO events_fts(events_fts, rowid, source, event_type, app, context_key, text_content)
        VALUES ('delete', old.id, old.source, old.event_type, old.app, old.context_key, old.text_content);
    END;

    CREATE TRIGGER IF NOT EXISTS events_au AFTER UPDATE ON events BEGIN
        INSERT INTO events_fts(events_fts, rowid, source, event_type, app, context_key, text_content)
        VALUES ('delete', old.id, old.source, old.event_type, old.app, old.context_key, old.text_content);
        INSERT INTO events_fts(rowid, source, event_type, app, context_key, text_content)
        VALUES (new.id, new.source, new.event_type, new.app, new.context_key, new.text_content);
    END;

    -- 2. Continuous activity spans (coalesced in daemon memory, flushed on focus change or periodically)
    CREATE TABLE IF NOT EXISTS activity_spans (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        start_ts INTEGER NOT NULL,           -- Unix epoch ms
        end_ts INTEGER NOT NULL,             -- Unix epoch ms
        duration_sec REAL NOT NULL,          -- (end_ts - start_ts) / 1000.0
        app TEXT NOT NULL,                   -- bundle id or app name
        app_name TEXT NOT NULL DEFAULT '',   -- human-readable app name
        window_title TEXT NOT NULL DEFAULT '',
        context_key TEXT NOT NULL DEFAULT '',-- normalized key (domain / project / chat)
        is_idle INTEGER NOT NULL DEFAULT 0,  -- 0 = active, 1 = idle/away
        input_events INTEGER NOT NULL DEFAULT 0 -- lightweight activity pulse count during span
    );

    CREATE INDEX IF NOT EXISTS idx_spans_start_ts ON activity_spans(start_ts);
    CREATE INDEX IF NOT EXISTS idx_spans_app_start ON activity_spans(app, start_ts);

    -- 3. Visual media frames (reserved for Phase 2: Feishu / visual capture + Apple Vision OCR)
    CREATE TABLE IF NOT EXISTS media_frames (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        app TEXT NOT NULL,
        window_title TEXT NOT NULL DEFAULT '',
        phash TEXT NOT NULL DEFAULT '',
        file_path TEXT NOT NULL DEFAULT '',
        ocr_text TEXT NOT NULL DEFAULT '',
        ocr_status TEXT NOT NULL DEFAULT 'pending', -- 'pending' | 'done' | 'failed'
        expired INTEGER NOT NULL DEFAULT 0
    );

    CREATE INDEX IF NOT EXISTS idx_media_ts ON media_frames(ts);
    CREATE INDEX IF NOT EXISTS idx_media_ocr_status ON media_frames(ocr_status);
    """
}