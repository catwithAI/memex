import Foundation
import Testing

@testable import MemexDaemonCore

@Suite struct EventBufferTests {
    private func event(_ index: Int, text: String = "") -> RawEvent {
        RawEvent(
            ts: Int64(index),
            source: "terminal",
            eventType: "cmd_exec",
            textContent: text.isEmpty ? "command \(index)" : text
        )
    }

    @Test func flushNowPersistsBufferedEvents() throws {
        let fixture = try BufferFixture()
        let buffer = fixture.buffer
        let store = fixture.store

        buffer.append(contentsOf: [event(1), event(2), event(3)])
        #expect(buffer.bufferedEventCount == 3)
        #expect(try store.eventCount() == 0)

        let result = buffer.flushNow()
        #expect(result == FlushResult(events: 3, spans: 0))
        #expect(try store.eventCount() == 3)
        #expect(buffer.bufferedCount == 0)

        // Flushing an empty buffer is a no-op.
        #expect(buffer.flushNow() == FlushResult())
    }

    @Test func thresholdTriggersAutomaticFlush() throws {
        let fixture = try BufferFixture(threshold: 2)
        let buffer = fixture.buffer
        let store = fixture.store

        buffer.append(event(1))
        #expect(buffer.bufferedEventCount == 1)
        #expect(try store.eventCount() == 0)

        buffer.append(event(2))
        #expect(TestSupport.waitUntil { (try? store.eventCount()) == 2 })
        #expect(buffer.bufferedCount == 0)
    }

    @Test func timerFlushesAutomatically() throws {
        let fixture = try BufferFixture(flushInterval: 0.15)
        let buffer = fixture.buffer
        let store = fixture.store
        buffer.start()

        buffer.append(event(1))
        #expect(TestSupport.waitUntil { (try? store.eventCount()) == 1 })
    }

    @Test func spansAreFlushedPromptly() throws {
        let fixture = try BufferFixture()
        let buffer = fixture.buffer
        let store = fixture.store
        let span = ActivitySpan(
            startTs: 100,
            endTs: 900,
            app: "com.apple.Terminal",
            appName: "Terminal",
            windowTitle: "zsh",
            contextKey: "memex",
            isIdle: false,
            inputEvents: 3
        )

        buffer.appendSpan(span)
        #expect(
            TestSupport.waitUntil { buffer.bufferedSpanCount == 0 && (try? store.spanCount()) == 1 },
            "appendSpan should request an immediate flush"
        )

        let stored = try store.recentSpans().first
        #expect(stored?.windowTitle == "zsh")
        #expect(abs((stored?.durationSec ?? 0) - 0.8) < 0.0001)
    }

    @Test func shutdownFlushesRemainingEventsAndSpans() throws {
        let fixture = try BufferFixture(threshold: 100)
        let buffer = fixture.buffer
        let store = fixture.store
        buffer.start()
        buffer.append(contentsOf: [event(1), event(2)])
        buffer.appendSpan(ActivitySpan(startTs: 1, endTs: 2, app: "com.test"))

        buffer.shutdown()

        #expect(buffer.isClosed)
        #expect(try store.eventCount() == 2)
        #expect(try store.spanCount() == 1)

        // Appends after shutdown are ignored.
        buffer.append(event(3))
        #expect(buffer.bufferedCount == 0)
        #expect(try store.eventCount() == 2)

        // shutdown is idempotent.
        buffer.shutdown()
        #expect(try store.eventCount() == 2)
    }

    @Test func concurrentAppendsAreSafe() throws {
        let fixture = try BufferFixture(flushInterval: 0.05, threshold: 500)
        let buffer = fixture.buffer
        let store = fixture.store
        buffer.start()

        let group = DispatchGroup()
        for worker in 0..<8 {
            DispatchQueue.global().async(group: group) {
                for index in 0..<50 {
                    let ts = Int64(worker * 1_000 + index)
                    buffer.append(
                        RawEvent(ts: ts, source: "terminal", eventType: "cmd_exec", textContent: "command \(ts)")
                    )
                }
            }
        }
        #expect(group.wait(timeout: .now() + 10) == .success)

        #expect(TestSupport.waitUntil(timeout: 10) { (try? store.eventCount()) == 400 })
    }
}