import Foundation
import Testing

@testable import MemexDaemonCore

@Suite struct SQLiteStoreTests {
    @Test func pragmasAndSchemaBootstrap() throws {
        let fixture = try StoreFixture()
        let store = fixture.store

        #expect(try store.pragma("journal_mode")?.lowercased() == "wal")
        #expect(try store.pragma("synchronous") == "1")
        #expect(try store.pragma("foreign_keys") == "1")
        #expect(try store.pragma("busy_timeout") == "5000")

        #expect(try store.metaValue("schema_version") == "1")

        let tables = Set(try store.tableNames())
        #expect(tables.contains("meta"))
        #expect(tables.contains("events"))
        #expect(tables.contains("activity_spans"))
        #expect(tables.contains("media_frames"))
        #expect(tables.contains("events_fts"))

        let triggers = Set(try store.triggerNames())
        #expect(triggers.contains("events_ai"))
        #expect(triggers.contains("events_ad"))
        #expect(triggers.contains("events_au"))

        #expect(try store.eventCount() == 0)
        #expect(try store.spanCount() == 0)
        #expect(try store.mediaFrameCount() == 0)
    }

    @Test func batchInsertEventsAndReadBack() throws {
        let fixture = try StoreFixture()
        let store = fixture.store

        let events = [
            RawEvent(
                ts: 1_733_627_700_000,
                source: "terminal",
                eventType: "cmd_exec",
                app: "com.apple.Terminal",
                contextKey: "memex",
                textContent: "git status",
                payloadJSON: #"{"command":"git status","exit_code":0}"#
            ),
            RawEvent(
                ts: 1_733_627_701_000,
                source: "browser",
                eventType: "page_visit",
                app: "com.google.Chrome",
                contextKey: "github.com",
                textContent: "GitHub repository",
                payloadJSON: #"{"url":"https://github.com","dwell_ms":15400}"#
            )
        ]

        try store.insert(events: events)

        #expect(try store.eventCount() == 2)
        let recent = try store.recentEvents(limit: 10)
        #expect(recent.count == 2)
        // Newest first by id.
        #expect(recent.first?.eventType == "page_visit")
        #expect(recent.first?.payloadJSON == #"{"url":"https://github.com","dwell_ms":15400}"#)
        #expect(recent.last?.textContent == "git status")
        #expect(recent.last?.source == "terminal")
        #expect(recent.last?.app == "com.apple.Terminal")
        #expect(recent.last?.contextKey == "memex")
    }

    @Test func ftsSearchMatchesTextAppAndSource() throws {
        let fixture = try StoreFixture()
        let store = fixture.store

        try store.insert(events: [
            RawEvent(
                ts: 1_000,
                source: "terminal",
                eventType: "cmd_exec",
                app: "com.apple.Terminal",
                contextKey: "memex",
                textContent: "git status inside the memex repository",
                payloadJSON: "{}"
            ),
            RawEvent(
                ts: 2_000,
                source: "browser",
                eventType: "page_visit",
                app: "com.google.Chrome",
                contextKey: "github.com",
                textContent: "serendipity and refactoring notes",
                payloadJSON: "{}"
            ),
            RawEvent(
                ts: 3_000,
                source: "clipboard",
                eventType: "clipboard_copy",
                app: "com.electron.lark",
                contextKey: "feishu",
                textContent: "quarterly planning document",
                payloadJSON: "{}"
            )
        ])

        let byText = try store.searchEvents(matching: "serendipity")
        #expect(byText.count == 1)
        #expect(byText.first?.eventType == "page_visit")

        let byApp = try store.searchEvents(matching: "terminal")
        #expect(byApp.count == 1)
        #expect(byApp.first?.source == "terminal")

        let byContext = try store.searchEvents(matching: "feishu")
        #expect(byContext.count == 1)
        #expect(byContext.first?.eventType == "clipboard_copy")

        #expect(try store.searchEvents(matching: "nonexistentterm").isEmpty)
        #expect(try store.searchEvents(matching: "   ").isEmpty)
        #expect(try store.searchEvents(matching: "the OR git OR quarterly", limit: 1).count == 1)
    }

    @Test func batchInsertSpansWithComputedDuration() throws {
        let fixture = try StoreFixture()
        let store = fixture.store

        let spans = [
            ActivitySpan(
                startTs: 1_000,
                endTs: 13_500,
                app: "com.apple.Terminal",
                appName: "Terminal",
                windowTitle: "zsh — memex",
                contextKey: "memex",
                isIdle: false,
                inputEvents: 7
            ),
            ActivitySpan(
                startTs: 13_500,
                endTs: 20_000,
                app: "com.apple.Terminal",
                appName: "Terminal",
                windowTitle: "",
                contextKey: "memex",
                isIdle: true,
                inputEvents: 0
            )
        ]

        try store.insert(spans: spans)
        #expect(try store.spanCount() == 2)

        let recent = try store.recentSpans(limit: 10)
        #expect(recent.count == 2)
        let idle = try #require(recent.first)
        #expect(idle.isIdle)
        #expect(abs(idle.durationSec - 6.5) < 0.0001)
        #expect(idle.startTs == 13_500)
        #expect(idle.endTs == 20_000)

        let active = try #require(recent.last)
        #expect(!active.isIdle)
        #expect(abs(active.durationSec - 12.5) < 0.0001)
        #expect(active.appName == "Terminal")
        #expect(active.windowTitle == "zsh — memex")
        #expect(active.inputEvents == 7)
    }

    @Test func insertEventsAndSpansInOneTransaction() throws {
        let fixture = try StoreFixture()
        let store = fixture.store

        try store.insert(
            events: [RawEvent(ts: 1, source: "system", eventType: "app_focus")],
            spans: [ActivitySpan(startTs: 1, endTs: 501, app: "com.test", isIdle: false)]
        )

        #expect(try store.eventCount() == 1)
        #expect(try store.spanCount() == 1)
    }

    @Test func emptyBatchIsNoOp() throws {
        let fixture = try StoreFixture()
        let store = fixture.store

        try store.insert(events: [], spans: [])
        #expect(try store.eventCount() == 0)
        #expect(try store.spanCount() == 0)
    }

    @Test func persistenceAcrossReopen() throws {
        let fixture = try StoreFixture()
        let path = fixture.databasePath

        try fixture.store.insert(events: [
            RawEvent(ts: 42, source: "system", eventType: "app_focus", textContent: "persisted")
        ])
        fixture.store.close()

        let reopened = try SQLiteStore(path: path)
        defer { reopened.close() }
        #expect(try reopened.eventCount() == 1)
        #expect(try reopened.recentEvents().first?.textContent == "persisted")
        #expect(try reopened.searchEvents(matching: "persisted").count == 1)
        #expect(try reopened.metaValue("schema_version") == "1")
    }

    @Test func writingAfterCloseThrows() throws {
        let fixture = try StoreFixture()
        let store = fixture.store
        store.close()

        #expect(throws: SQLiteError.closed) {
            try store.insert(events: [RawEvent(ts: 1, source: "system", eventType: "x")])
        }
        #expect(throws: SQLiteError.closed) {
            try store.eventCount()
        }
        // close is idempotent
        store.close()
    }
}