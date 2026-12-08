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
    source TEXT NOT NULL,                -- 'system' | 'terminal' | 'browser' | 'im' | 'clipboard'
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

-- 3. Visual media frames (Phase 2: Office/IM visual capture + Apple Vision OCR)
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

-- ============================================================================
-- memory.db schema (Single Writer: Python `memex` cold path)
-- ============================================================================
-- Pragmas expected on every connection (same as raw.db):
--   PRAGMA journal_mode = WAL;
--   PRAGMA synchronous = NORMAL;
--   PRAGMA foreign_keys = ON;
--   PRAGMA busy_timeout = 5000;
--
-- Convention: every timestamp column is INTEGER NOT NULL Unix epoch in ms.

-- 4. Incremental cursors for the two-tier digestion pipeline
CREATE TABLE IF NOT EXISTS cursors (
    name TEXT PRIMARY KEY,               -- 'events' (L1) | 'l2_sessions' (L2)
    last_event_id INTEGER NOT NULL DEFAULT 0,
    updated_ts INTEGER NOT NULL          -- Unix epoch ms
);

-- 5. L1 session summaries (produced by `memex digest`)
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY,
    start_ts INTEGER NOT NULL,           -- Unix epoch ms
    end_ts INTEGER NOT NULL,             -- Unix epoch ms
    title TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    project TEXT NOT NULL DEFAULT '',
    people_json TEXT NOT NULL DEFAULT '[]',
    decisions_json TEXT NOT NULL DEFAULT '[]',
    open_questions_json TEXT NOT NULL DEFAULT '[]',
    source_event_ids_json TEXT NOT NULL DEFAULT '[]',
    created_ts INTEGER NOT NULL          -- Unix epoch ms
);

CREATE INDEX IF NOT EXISTS idx_sessions_start_ts ON sessions(start_ts);
CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project);

-- 6. Long-term memories (produced/updated by `memex consolidate`)
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY,
    category TEXT NOT NULL,              -- 'project' | 'decision' | 'person' | 'preference' | 'habit' | 'open_question'
    key TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0.5,
    source_session_ids_json TEXT NOT NULL DEFAULT '[]',
    created_ts INTEGER NOT NULL,         -- Unix epoch ms
    updated_ts INTEGER NOT NULL          -- Unix epoch ms
);

CREATE INDEX IF NOT EXISTS idx_memories_category ON memories(category);
CREATE INDEX IF NOT EXISTS idx_memories_category_key ON memories(category, key);

-- 7. Behavior / digest patterns (`daily_activity`, `daily_digest`)
CREATE TABLE IF NOT EXISTS patterns (
    id INTEGER PRIMARY KEY,
    period_start_ts INTEGER NOT NULL,    -- Unix epoch ms
    period_end_ts INTEGER NOT NULL,      -- Unix epoch ms
    pattern_type TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    created_ts INTEGER NOT NULL          -- Unix epoch ms
);

CREATE INDEX IF NOT EXISTS idx_patterns_type_period
    ON patterns(pattern_type, period_start_ts, period_end_ts);

-- 8. Compaction / LLM observability (one row per digest or consolidate run)
CREATE TABLE IF NOT EXISTS digest_runs (
    id INTEGER PRIMARY KEY,
    started_ts INTEGER NOT NULL,         -- Unix epoch ms
    finished_ts INTEGER NOT NULL,        -- Unix epoch ms
    tier TEXT NOT NULL,                  -- 'l1' | 'l2'
    model TEXT NOT NULL DEFAULT '',      -- profile/model that handled the run
    cursor_before INTEGER NOT NULL,
    cursor_after INTEGER NOT NULL,
    events_scanned INTEGER NOT NULL DEFAULT 0,
    chunks INTEGER NOT NULL DEFAULT 0,
    raw_chars INTEGER NOT NULL DEFAULT 0,        -- input characters before compaction
    compacted_chars INTEGER NOT NULL DEFAULT 0,  -- characters actually sent to the LLM
    compression_ratio REAL NOT NULL DEFAULT 0,   -- compacted_chars / raw_chars
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ok',   -- 'ok' | 'empty' | 'error'
    error TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_digest_runs_started_ts ON digest_runs(started_ts);
CREATE INDEX IF NOT EXISTS idx_digest_runs_tier_started ON digest_runs(tier, started_ts);

-- 9. Standard FTS5 indexes over derived sessions/memories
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

-- 10. CJK-friendly trigram FTS5 indexes (no embeddings yet)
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
