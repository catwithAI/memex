import Foundation
import Testing

@testable import MemexDaemonCore

@Suite struct MediaFramesStoreTests {
    @Test func insertAndQueryPendingFrames() throws {
        let fixture = try StoreFixture()
        let store = fixture.store

        let firstID = try store.insertMediaFrame(
            MediaFrameRecord(
                ts: 1_700_000_000_000,
                app: "com.electron.lark",
                windowTitle: "产品讨论",
                phash: "0123456789abcdef",
                filePath: "/tmp/one.jpg"
            )
        )
        let secondID = try store.insertMediaFrame(
            MediaFrameRecord(
                ts: 1_700_000_001_000,
                app: "com.tinyspeck.slackmacgap",
                windowTitle: "engineering",
                phash: "fedcba9876543210",
                filePath: "/tmp/two.jpg"
            )
        )

        #expect(firstID > 0)
        #expect(secondID == firstID + 1)
        #expect(try store.mediaFrameCount() == 2)

        let pending = try store.pendingMediaFrames(limit: 10)
        #expect(pending.map(\.id) == [firstID, secondID])
        let first = try #require(pending.first)
        #expect(first.ts == 1_700_000_000_000)
        #expect(first.app == "com.electron.lark")
        #expect(first.windowTitle == "产品讨论")
        #expect(first.phash == "0123456789abcdef")
        #expect(first.filePath == "/tmp/one.jpg")
        #expect(first.ocrText.isEmpty)
        #expect(first.ocrStatus == "pending")
        #expect(!first.expired)

        #expect(try store.pendingMediaFrames(limit: 1).count == 1)
        #expect(try store.pendingMediaFrames(limit: 0).count == 1)
    }

    @Test func completeFrameWritesEventAtomicallyAndIsSearchable() throws {
        let fixture = try StoreFixture()
        let store = fixture.store

        let id = try store.insertMediaFrame(
            MediaFrameRecord(
                ts: 1_700_000_000_123,
                app: "com.electron.lark",
                windowTitle: "产品讨论",
                phash: "abc",
                filePath: "/tmp/frame.jpg"
            )
        )

        let event = RawEvent(
            ts: 1_700_000_000_123,
            source: "im",
            eventType: "screen_ocr",
            app: "com.electron.lark",
            contextKey: "产品讨论",
            textContent: "Alice: quarterly planning is on Friday",
            payloadJSON: #"{"app_alias":"feishu","frame_id":1,"char_count":38}"#
        )

        try store.completeMediaFrameOCR(id: id, ocrText: event.textContent, expired: true, event: event)

        let frame = try #require(try store.mediaFrame(id: id))
        #expect(frame.ocrStatus == "done")
        #expect(frame.ocrText == "Alice: quarterly planning is on Friday")
        #expect(frame.expired)

        #expect(try store.pendingMediaFrames(limit: 10).isEmpty)
        #expect(try store.eventCount() == 1)

        let stored = try #require(try store.searchEvents(matching: "quarterly").first)
        #expect(stored.source == "im")
        #expect(stored.eventType == "screen_ocr")
        #expect(stored.app == "com.electron.lark")
        #expect(stored.contextKey == "产品讨论")
        #expect(stored.ts == 1_700_000_000_123)
        #expect(stored.payloadJSON.contains("\"app_alias\":\"feishu\""))
    }

    @Test func completeFrameWithoutEventStillMarksDone() throws {
        let fixture = try StoreFixture()
        let store = fixture.store

        let id = try store.insertMediaFrame(
            MediaFrameRecord(ts: 42, app: "com.alibaba.DingTalkMac", filePath: "/tmp/x.jpg")
        )
        try store.completeMediaFrameOCR(id: id, ocrText: "", expired: false, event: nil)

        let frame = try #require(try store.mediaFrame(id: id))
        #expect(frame.ocrStatus == "done")
        #expect(frame.ocrText.isEmpty)
        #expect(!frame.expired)
        #expect(try store.eventCount() == 0)
    }

    @Test func completingUnknownFrameRollsBackEventInsert() throws {
        let fixture = try StoreFixture()
        let store = fixture.store

        let orphan = RawEvent(ts: 1, source: "im", eventType: "screen_ocr", textContent: "orphan")

        #expect(throws: SQLiteError.self) {
            try store.completeMediaFrameOCR(id: 999, ocrText: "orphan", expired: false, event: orphan)
        }
        #expect(try store.eventCount() == 0)
        #expect(try store.mediaFrameCount() == 0)
    }

    @Test func markFailedDoesNotCreateEvent() throws {
        let fixture = try StoreFixture()
        let store = fixture.store

        let id = try store.insertMediaFrame(
            MediaFrameRecord(ts: 7, app: "com.tinyspeck.slackmacgap", filePath: "/tmp/missing.jpg")
        )
        try store.markMediaFrameFailed(id: id, expired: false)

        let frame = try #require(try store.mediaFrame(id: id))
        #expect(frame.ocrStatus == "failed")
        #expect(!frame.expired)
        #expect(try store.eventCount() == 0)
        #expect(try store.pendingMediaFrames(limit: 10).isEmpty)

        try store.markMediaFrameFailed(id: id, expired: true)
        #expect(try store.mediaFrame(id: id)?.expired == true)
    }

    @Test func statsAggregateStatuses() throws {
        let fixture = try StoreFixture()
        let store = fixture.store

        let pending = try store.insertMediaFrame(
            MediaFrameRecord(ts: 1, app: "a", filePath: "/tmp/a.jpg")
        )
        let done = try store.insertMediaFrame(
            MediaFrameRecord(ts: 2, app: "b", filePath: "/tmp/b.jpg")
        )
        let failed = try store.insertMediaFrame(
            MediaFrameRecord(ts: 3, app: "c", filePath: "/tmp/c.jpg")
        )
        _ = try store.insertMediaFrame(
            MediaFrameRecord(ts: 4, app: "d", filePath: "/tmp/d.jpg")
        )

        try store.completeMediaFrameOCR(id: done, ocrText: "text", expired: true, event: nil)
        try store.markMediaFrameFailed(id: failed, expired: false)

        let stats = try store.mediaFrameStats()
        #expect(stats.total == 4)
        #expect(stats.pending == 2)
        #expect(stats.done == 1)
        #expect(stats.failed == 1)
        #expect(stats.expired == 1)

        let recomputed = try store.mediaFrameStats()
        let frameCount = try store.mediaFrameCount()
        #expect(recomputed.total == frameCount)
        #expect(pending > 0)

        let recent = try store.recentMediaFrames(limit: 10)
        #expect(recent.count == 4)
        #expect(recent.first?.ts == 4)
    }

    @Test func emptyStatsAreZero() throws {
        let fixture = try StoreFixture()
        #expect(try fixture.store.mediaFrameStats() == .zero)
    }
}