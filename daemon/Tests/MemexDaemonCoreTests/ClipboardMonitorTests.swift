import Foundation
import Testing

@testable import MemexDaemonCore

@Suite struct ClipboardMonitorTests {
    private func makeMonitor(
        fixture: BufferFixture,
        changes: TestBox<Int>,
        text: TestBox<String?>,
        frontmost: TestBox<ClipboardMonitor.FrontmostApp?>,
        clock: ManualClock,
        maxBytes: Int = ClipboardMonitor.defaultMaxBytes
    ) -> ClipboardMonitor {
        ClipboardMonitor(
            buffer: fixture.buffer,
            maxBytes: maxBytes,
            now: clock.clock,
            changeCountProvider: { changes.value },
            textProvider: { text.value },
            frontmostProvider: { frontmost.value }
        )
    }

    @Test func firstPollOnlyRecordsBaseline() throws {
        let fixture = try BufferFixture()
        let changes = TestBox(5)
        let text = TestBox<String?>("pre-existing clipboard")
        let frontmost = TestBox<ClipboardMonitor.FrontmostApp?>(nil)
        let monitor = makeMonitor(
            fixture: fixture,
            changes: changes,
            text: text,
            frontmost: frontmost,
            clock: ManualClock(1_000)
        )

        monitor.pollOnce()
        #expect(fixture.buffer.bufferedCount == 0)
    }

    @Test func changedPasteboardEmitsClipboardCopy() throws {
        let fixture = try BufferFixture()
        let changes = TestBox(10)
        let text = TestBox<String?>("hello")
        let frontmost = TestBox<ClipboardMonitor.FrontmostApp?>(
            .init(name: "Safari", bundleID: "com.apple.Safari")
        )
        let clock = ManualClock(1_000)
        let monitor = makeMonitor(
            fixture: fixture,
            changes: changes,
            text: text,
            frontmost: frontmost,
            clock: clock
        )

        monitor.pollOnce() // baseline at changeCount 10
        changes.value = 11
        clock.set(2_500)
        monitor.pollOnce()

        #expect(fixture.buffer.bufferedEventCount == 1)
        fixture.buffer.flushNow()

        let stored = try #require(try fixture.store.recentEvents().first)
        #expect(stored.source == "clipboard")
        #expect(stored.eventType == "clipboard_copy")
        #expect(stored.textContent == "hello")
        #expect(stored.app == "com.apple.Safari")
        #expect(stored.contextKey == "com.apple.Safari")
        #expect(stored.ts == 2_500)

        let payload = try TestSupport.jsonObject(Data(stored.payloadJSON.utf8))
        #expect(payload["length"] as? Int == 5)
        #expect(payload["frontmost_app"] as? String == "Safari")
        #expect(payload["truncated"] as? Bool == false)
    }

    @Test func unchangedOrNonTextPasteboardDoesNotEmit() throws {
        let fixture = try BufferFixture()
        let changes = TestBox(10)
        let text = TestBox<String?>("hello")
        let frontmost = TestBox<ClipboardMonitor.FrontmostApp?>(nil)
        let monitor = makeMonitor(
            fixture: fixture,
            changes: changes,
            text: text,
            frontmost: frontmost,
            clock: ManualClock(0)
        )

        monitor.pollOnce()
        monitor.pollOnce() // unchanged
        #expect(fixture.buffer.bufferedCount == 0)

        changes.value = 12
        text.value = nil // e.g. an image on the pasteboard
        monitor.pollOnce()
        #expect(fixture.buffer.bufferedCount == 0)

        // A new string with the same changeCount must not re-emit.
        text.value = "late"
        monitor.pollOnce()
        #expect(fixture.buffer.bufferedCount == 0)

        changes.value = 13
        monitor.pollOnce()
        #expect(fixture.buffer.bufferedEventCount == 1)
    }

    @Test func largeClipboardIsTruncatedTo32KB() throws {
        let fixture = try BufferFixture()
        let changes = TestBox(1)
        let text = TestBox<String?>(String(repeating: "a", count: 40_000))
        let frontmost = TestBox<ClipboardMonitor.FrontmostApp?>(nil)
        let monitor = makeMonitor(
            fixture: fixture,
            changes: changes,
            text: text,
            frontmost: frontmost,
            clock: ManualClock(0)
        )

        monitor.pollOnce()
        changes.value = 2
        monitor.pollOnce()
        fixture.buffer.flushNow()

        let stored = try #require(try fixture.store.recentEvents().first)
        #expect(stored.textContent.utf8.count == 32 * 1024)

        let payload = try TestSupport.jsonObject(Data(stored.payloadJSON.utf8))
        #expect(payload["truncated"] as? Bool == true)
        #expect(payload["length"] as? Int == 40_000)
    }

    @Test func truncationNeverSplitsUTF8Scalars() throws {
        let fixture = try BufferFixture()
        let changes = TestBox(1)
        let text = TestBox<String?>("héllo wörld")
        let frontmost = TestBox<ClipboardMonitor.FrontmostApp?>(nil)
        let monitor = makeMonitor(
            fixture: fixture,
            changes: changes,
            text: text,
            frontmost: frontmost,
            clock: ManualClock(0),
            maxBytes: 8
        )

        monitor.pollOnce()
        changes.value = 2
        monitor.pollOnce()
        fixture.buffer.flushNow()

        let stored = try #require(try fixture.store.recentEvents().first)
        #expect(stored.textContent.utf8.count <= 8)
        #expect(!stored.textContent.contains("\u{FFFD}"))
        #expect(stored.textContent.hasPrefix("héllo"))

        let payload = try TestSupport.jsonObject(Data(stored.payloadJSON.utf8))
        #expect(payload["length"] as? Int == 11)
    }

    @Test func timerPollingEmitsAutomatically() throws {
        let fixture = try BufferFixture()
        let changes = TestBox(1)
        let text = TestBox<String?>("initial")
        let frontmost = TestBox<ClipboardMonitor.FrontmostApp?>(nil)
        let now: ClipboardMonitor.Clock = { 1 }
        let monitor = ClipboardMonitor(
            buffer: fixture.buffer,
            interval: 0.1,
            now: now,
            changeCountProvider: { changes.value },
            textProvider: { text.value },
            frontmostProvider: { frontmost.value }
        )

        monitor.start()
        changes.value = 2
        text.value = "timed copy"
        #expect(TestSupport.waitUntil { fixture.buffer.bufferedEventCount == 1 })
        monitor.stop()
    }

    @Test func stringTruncationHelper() {
        #expect(String("abc").truncatedUTF8(maxBytes: 2).text == "ab")
        #expect(String("abc").truncatedUTF8(maxBytes: 2).truncated)
        #expect(String("abc").truncatedUTF8(maxBytes: 3).text == "abc")
        #expect(!String("abc").truncatedUTF8(maxBytes: 3).truncated)
        #expect(String("éé").truncatedUTF8(maxBytes: 3).text == "é")
        #expect(String("éé").truncatedUTF8(maxBytes: 4).text == "éé")
        #expect(String("").truncatedUTF8(maxBytes: 10).text == "")
        #expect(String("x").truncatedUTF8(maxBytes: 0).truncated)
    }
}