import Foundation
import SQLite3

/// Errors surfaced by `SQLiteStore`.
public enum SQLiteError: Error, Equatable, CustomStringConvertible {
    case openFailed(path: String, message: String)
    case prepareFailed(sql: String, message: String)
    case stepFailed(sql: String, message: String)
    case bindFailed(index: Int32, message: String)
    case execFailed(sql: String, message: String)
    case closed

    public var description: String {
        switch self {
        case .openFailed(let path, let message):
            return "failed to open SQLite database at \(path): \(message)"
        case .prepareFailed(let sql, let message):
            return "failed to prepare SQL '\(sql)': \(message)"
        case .stepFailed(let sql, let message):
            return "failed to execute SQL '\(sql)': \(message)"
        case .bindFailed(let index, let message):
            return "failed to bind parameter \(index): \(message)"
        case .execFailed(let sql, let message):
            return "failed to execute SQL '\(sql)': \(message)"
        case .closed:
            return "database connection is closed"
        }
    }

    fileprivate static func summarize(_ sql: String) -> String {
        let compact = sql
            .split(whereSeparator: { $0.isWhitespace })
            .joined(separator: " ")
        return compact.count > 160 ? String(compact.prefix(160)) + "…" : compact
    }
}

/// A row read back from the `events` table.
public struct StoredEvent: Equatable, Sendable {
    public var id: Int64
    public var ts: Int64
    public var source: String
    public var eventType: String
    public var app: String
    public var contextKey: String
    public var textContent: String
    public var payloadJSON: String
}

/// A row read back from the `activity_spans` table.
public struct StoredSpan: Equatable, Sendable {
    public var id: Int64
    public var startTs: Int64
    public var endTs: Int64
    public var durationSec: Double
    public var app: String
    public var appName: String
    public var windowTitle: String
    public var contextKey: String
    public var isIdle: Bool
    public var inputEvents: Int
}

/// Single-writer SQLite store for `<data_dir>/raw.db`.
///
/// All access is serialized through an internal recursive lock, so the store
/// is safe to hand to a flush queue and read from health checks/tests.
public final class SQLiteStore: @unchecked Sendable {
    private struct Statement {
        let sql: String
        let handle: OpaquePointer
    }

    private let lock = NSRecursiveLock()
    private let path: String
    private var db: OpaquePointer?

    public init(path: String) throws {
        self.path = path
        let parent = URL(fileURLWithPath: path).deletingLastPathComponent()
        do {
            try FileManager.default.createDirectory(at: parent, withIntermediateDirectories: true)
        } catch {
            throw SQLiteError.openFailed(path: path, message: error.localizedDescription)
        }

        var handle: OpaquePointer?
        let flags = SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE | SQLITE_OPEN_FULLMUTEX
        let rc = sqlite3_open_v2(path, &handle, flags, nil)
        guard rc == SQLITE_OK, let handle else {
            let message = handle.map { String(cString: sqlite3_errmsg($0)) } ?? "error code \(rc)"
            if let handle { sqlite3_close_v2(handle) }
            throw SQLiteError.openFailed(path: path, message: message)
        }
        db = handle

        do {
            sqlite3_busy_timeout(handle, 5_000)
            try execute("PRAGMA journal_mode = WAL;")
            try execute("PRAGMA synchronous = NORMAL;")
            try execute("PRAGMA foreign_keys = ON;")
            try execute("PRAGMA busy_timeout = 5000;")
            try execute(Schema.sql)
        } catch {
            sqlite3_close_v2(handle)
            db = nil
            throw error
        }
    }

    deinit {
        if let db {
            sqlite3_close_v2(db)
        }
    }

    public var databasePath: String { path }

    // MARK: - Lifecycle

    public func close() {
        lock.lock()
        defer { lock.unlock() }
        if let db {
            sqlite3_close_v2(db)
            self.db = nil
        }
    }

    // MARK: - Writing

    /// Inserts events and spans in one transaction. Either everything lands or
    /// nothing does.
    public func insert(events: [RawEvent], spans: [ActivitySpan]) throws {
        guard !events.isEmpty || !spans.isEmpty else { return }
        lock.lock()
        defer { lock.unlock() }
        let db = try database()

        try execute("BEGIN IMMEDIATE;", on: db)
        do {
            if !events.isEmpty {
                try insertEvents(events, on: db)
            }
            if !spans.isEmpty {
                try insertSpans(spans, on: db)
            }
            try execute("COMMIT;", on: db)
        } catch {
            try? execute("ROLLBACK;", on: db)
            throw error
        }
    }

    public func insert(events: [RawEvent]) throws {
        try insert(events: events, spans: [])
    }

    public func insert(spans: [ActivitySpan]) throws {
        try insert(events: [], spans: spans)
    }

    private func insertEvents(_ events: [RawEvent], on db: OpaquePointer) throws {
        let sql = """
        INSERT INTO events (ts, source, event_type, app, context_key, text_content, payload_json)
        VALUES (?, ?, ?, ?, ?, ?, ?);
        """
        let statement = try prepare(sql, on: db)
        defer { sqlite3_finalize(statement.handle) }

        for event in events {
            sqlite3_reset(statement.handle)
            sqlite3_clear_bindings(statement.handle)
            try bindText(statement, index: 1, value: String(event.ts))
            try bindText(statement, index: 2, value: event.source)
            try bindText(statement, index: 3, value: event.eventType)
            try bindText(statement, index: 4, value: event.app)
            try bindText(statement, index: 5, value: event.contextKey)
            try bindText(statement, index: 6, value: event.textContent)
            try bindText(statement, index: 7, value: event.payloadJSON.isEmpty ? "{}" : event.payloadJSON)
            try stepDone(statement, on: db)
        }
    }

    private func insertSpans(_ spans: [ActivitySpan], on db: OpaquePointer) throws {
        let sql = """
        INSERT INTO activity_spans
            (start_ts, end_ts, duration_sec, app, app_name, window_title, context_key, is_idle, input_events)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
        """
        let statement = try prepare(sql, on: db)
        defer { sqlite3_finalize(statement.handle) }

        for span in spans {
            sqlite3_reset(statement.handle)
            sqlite3_clear_bindings(statement.handle)
            try bindInt64(statement, index: 1, value: span.startTs)
            try bindInt64(statement, index: 2, value: span.endTs)
            try bindDouble(statement, index: 3, value: span.durationSec)
            try bindText(statement, index: 4, value: span.app)
            try bindText(statement, index: 5, value: span.appName)
            try bindText(statement, index: 6, value: span.windowTitle)
            try bindText(statement, index: 7, value: span.contextKey)
            try bindInt64(statement, index: 8, value: span.isIdle ? 1 : 0)
            try bindInt64(statement, index: 9, value: Int64(span.inputEvents))
            try stepDone(statement, on: db)
        }
    }

    // MARK: - Reading

    /// Full-text search against `events_fts`, newest first.
    public func searchEvents(matching query: String, limit: Int = 50) throws -> [StoredEvent] {
        let trimmed = query.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return [] }
        let cappedLimit = max(1, min(limit, 1_000))

        lock.lock()
        defer { lock.unlock() }
        let db = try database()

        let sql = """
        SELECT e.id, e.ts, e.source, e.event_type, e.app, e.context_key, e.text_content, e.payload_json
        FROM events e
        WHERE e.id IN (SELECT rowid FROM events_fts WHERE events_fts MATCH ?)
        ORDER BY e.ts DESC, e.id DESC
        LIMIT ?;
        """
        let statement = try prepare(sql, on: db)
        defer { sqlite3_finalize(statement.handle) }

        try bindText(statement, index: 1, value: trimmed)
        try bindInt64(statement, index: 2, value: Int64(cappedLimit))

        var results: [StoredEvent] = []
        while true {
            let rc = sqlite3_step(statement.handle)
            if rc == SQLITE_DONE { break }
            guard rc == SQLITE_ROW else {
                throw SQLiteError.stepFailed(sql: SQLiteError.summarize(sql), message: lastErrorMessage(on: db))
            }
            results.append(
                StoredEvent(
                    id: sqlite3_column_int64(statement.handle, 0),
                    ts: sqlite3_column_int64(statement.handle, 1),
                    source: columnText(statement.handle, 2),
                    eventType: columnText(statement.handle, 3),
                    app: columnText(statement.handle, 4),
                    contextKey: columnText(statement.handle, 5),
                    textContent: columnText(statement.handle, 6),
                    payloadJSON: columnText(statement.handle, 7)
                )
            )
        }
        return results
    }

    /// Newest events without an FTS query (used by tests and debug tooling).
    public func recentEvents(limit: Int = 50) throws -> [StoredEvent] {
        let cappedLimit = max(1, min(limit, 1_000))
        lock.lock()
        defer { lock.unlock() }
        let db = try database()

        let sql = """
        SELECT id, ts, source, event_type, app, context_key, text_content, payload_json
        FROM events ORDER BY id DESC LIMIT ?;
        """
        let statement = try prepare(sql, on: db)
        defer { sqlite3_finalize(statement.handle) }
        try bindInt64(statement, index: 1, value: Int64(cappedLimit))

        var results: [StoredEvent] = []
        while true {
            let rc = sqlite3_step(statement.handle)
            if rc == SQLITE_DONE { break }
            guard rc == SQLITE_ROW else {
                throw SQLiteError.stepFailed(sql: SQLiteError.summarize(sql), message: lastErrorMessage(on: db))
            }
            results.append(
                StoredEvent(
                    id: sqlite3_column_int64(statement.handle, 0),
                    ts: sqlite3_column_int64(statement.handle, 1),
                    source: columnText(statement.handle, 2),
                    eventType: columnText(statement.handle, 3),
                    app: columnText(statement.handle, 4),
                    contextKey: columnText(statement.handle, 5),
                    textContent: columnText(statement.handle, 6),
                    payloadJSON: columnText(statement.handle, 7)
                )
            )
        }
        return results
    }

    public func recentSpans(limit: Int = 50) throws -> [StoredSpan] {
        let cappedLimit = max(1, min(limit, 1_000))
        lock.lock()
        defer { lock.unlock() }
        let db = try database()

        let sql = """
        SELECT id, start_ts, end_ts, duration_sec, app, app_name, window_title, context_key, is_idle, input_events
        FROM activity_spans ORDER BY id DESC LIMIT ?;
        """
        let statement = try prepare(sql, on: db)
        defer { sqlite3_finalize(statement.handle) }
        try bindInt64(statement, index: 1, value: Int64(cappedLimit))

        var results: [StoredSpan] = []
        while true {
            let rc = sqlite3_step(statement.handle)
            if rc == SQLITE_DONE { break }
            guard rc == SQLITE_ROW else {
                throw SQLiteError.stepFailed(sql: SQLiteError.summarize(sql), message: lastErrorMessage(on: db))
            }
            results.append(
                StoredSpan(
                    id: sqlite3_column_int64(statement.handle, 0),
                    startTs: sqlite3_column_int64(statement.handle, 1),
                    endTs: sqlite3_column_int64(statement.handle, 2),
                    durationSec: sqlite3_column_double(statement.handle, 3),
                    app: columnText(statement.handle, 4),
                    appName: columnText(statement.handle, 5),
                    windowTitle: columnText(statement.handle, 6),
                    contextKey: columnText(statement.handle, 7),
                    isIdle: sqlite3_column_int64(statement.handle, 8) != 0,
                    inputEvents: Int(sqlite3_column_int64(statement.handle, 9))
                )
            )
        }
        return results
    }

    public func eventCount() throws -> Int {
        Int(try scalarInt("SELECT COUNT(*) FROM events;"))
    }

    public func spanCount() throws -> Int {
        Int(try scalarInt("SELECT COUNT(*) FROM activity_spans;"))
    }

    public func mediaFrameCount() throws -> Int {
        Int(try scalarInt("SELECT COUNT(*) FROM media_frames;"))
    }

    /// Reads a `meta` value, e.g. `schema_version`.
    public func metaValue(_ key: String) throws -> String? {
        lock.lock()
        defer { lock.unlock() }
        let db = try database()

        let sql = "SELECT value FROM meta WHERE key = ?;"
        let statement = try prepare(sql, on: db)
        defer { sqlite3_finalize(statement.handle) }
        try bindText(statement, index: 1, value: key)

        let rc = sqlite3_step(statement.handle)
        if rc == SQLITE_ROW {
            return columnText(statement.handle, 0)
        }
        if rc == SQLITE_DONE {
            return nil
        }
        throw SQLiteError.stepFailed(sql: SQLiteError.summarize(sql), message: lastErrorMessage(on: db))
    }

    /// Reads `PRAGMA <name>` as text, used by tests/diagnostics.
    public func pragma(_ name: String) throws -> String? {
        let sanitized = name.filter { $0.isLetter || $0 == "_" }
        guard !sanitized.isEmpty else { return nil }
        return try scalarString("PRAGMA \(sanitized);")
    }

    public func tableNames() throws -> [String] {
        lock.lock()
        defer { lock.unlock() }
        let db = try database()

        let sql = "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' ORDER BY name;"
        let statement = try prepare(sql, on: db)
        defer { sqlite3_finalize(statement.handle) }

        var names: [String] = []
        while true {
            let rc = sqlite3_step(statement.handle)
            if rc == SQLITE_DONE { break }
            guard rc == SQLITE_ROW else {
                throw SQLiteError.stepFailed(sql: SQLiteError.summarize(sql), message: lastErrorMessage(on: db))
            }
            names.append(columnText(statement.handle, 0))
        }
        return names
    }

    public func triggerNames() throws -> [String] {
        lock.lock()
        defer { lock.unlock() }
        let db = try database()

        let sql = "SELECT name FROM sqlite_master WHERE type = 'trigger' ORDER BY name;"
        let statement = try prepare(sql, on: db)
        defer { sqlite3_finalize(statement.handle) }

        var names: [String] = []
        while true {
            let rc = sqlite3_step(statement.handle)
            if rc == SQLITE_DONE { break }
            guard rc == SQLITE_ROW else {
                throw SQLiteError.stepFailed(sql: SQLiteError.summarize(sql), message: lastErrorMessage(on: db))
            }
            names.append(columnText(statement.handle, 0))
        }
        return names
    }

    private func scalarInt(_ sql: String) throws -> Int64 {
        lock.lock()
        defer { lock.unlock() }
        let db = try database()

        let statement = try prepare(sql, on: db)
        defer { sqlite3_finalize(statement.handle) }

        let rc = sqlite3_step(statement.handle)
        if rc == SQLITE_ROW {
            return sqlite3_column_int64(statement.handle, 0)
        }
        if rc == SQLITE_DONE {
            return 0
        }
        throw SQLiteError.stepFailed(sql: SQLiteError.summarize(sql), message: lastErrorMessage(on: db))
    }

    private func scalarString(_ sql: String) throws -> String? {
        lock.lock()
        defer { lock.unlock() }
        let db = try database()

        let statement = try prepare(sql, on: db)
        defer { sqlite3_finalize(statement.handle) }

        let rc = sqlite3_step(statement.handle)
        if rc == SQLITE_ROW {
            if sqlite3_column_type(statement.handle, 0) == SQLITE_NULL { return nil }
            return columnText(statement.handle, 0)
        }
        if rc == SQLITE_DONE {
            return nil
        }
        throw SQLiteError.stepFailed(sql: SQLiteError.summarize(sql), message: lastErrorMessage(on: db))
    }

    // MARK: - SQLite plumbing

    private func database() throws -> OpaquePointer {
        guard let db else { throw SQLiteError.closed }
        return db
    }

    private func prepare(_ sql: String, on db: OpaquePointer) throws -> Statement {
        var handle: OpaquePointer?
        let rc = sqlite3_prepare_v2(db, sql, -1, &handle, nil)
        guard rc == SQLITE_OK, let handle else {
            throw SQLiteError.prepareFailed(
                sql: SQLiteError.summarize(sql),
                message: lastErrorMessage(on: db)
            )
        }
        return Statement(sql: sql, handle: handle)
    }

    private func execute(_ sql: String, on db: OpaquePointer? = nil) throws {
        let handle = try db ?? database()
        var errorMessage: UnsafeMutablePointer<CChar>?
        let rc = sqlite3_exec(handle, sql, nil, nil, &errorMessage)
        guard rc == SQLITE_OK else {
            let message = errorMessage.map { String(cString: $0) } ?? lastErrorMessage(on: handle)
            if let errorMessage {
                sqlite3_free(errorMessage)
            }
            throw SQLiteError.execFailed(sql: SQLiteError.summarize(sql), message: message)
        }
        if let errorMessage {
            sqlite3_free(errorMessage)
        }
    }

    private func stepDone(_ statement: Statement, on db: OpaquePointer) throws {
        let rc = sqlite3_step(statement.handle)
        guard rc == SQLITE_DONE else {
            throw SQLiteError.stepFailed(
                sql: SQLiteError.summarize(statement.sql),
                message: lastErrorMessage(on: db)
            )
        }
    }

    private func bindText(_ statement: Statement, index: Int32, value: String) throws {
        let transient = unsafeBitCast(-1, to: sqlite3_destructor_type.self)
        let rc = sqlite3_bind_text(statement.handle, index, value, -1, transient)
        guard rc == SQLITE_OK else {
            throw SQLiteError.bindFailed(index: index, message: lastErrorMessage(on: nil))
        }
    }

    private func bindInt64(_ statement: Statement, index: Int32, value: Int64) throws {
        let rc = sqlite3_bind_int64(statement.handle, index, value)
        guard rc == SQLITE_OK else {
            throw SQLiteError.bindFailed(index: index, message: lastErrorMessage(on: nil))
        }
    }

    private func bindDouble(_ statement: Statement, index: Int32, value: Double) throws {
        let rc = sqlite3_bind_double(statement.handle, index, value)
        guard rc == SQLITE_OK else {
            throw SQLiteError.bindFailed(index: index, message: lastErrorMessage(on: nil))
        }
    }

    private func columnText(_ statement: OpaquePointer, _ index: Int32) -> String {
        guard let text = sqlite3_column_text(statement, index) else { return "" }
        return String(cString: text)
    }

    private func lastErrorMessage(on db: OpaquePointer?) -> String {
        guard let db else { return "database is closed" }
        return String(cString: sqlite3_errmsg(db))
    }
}