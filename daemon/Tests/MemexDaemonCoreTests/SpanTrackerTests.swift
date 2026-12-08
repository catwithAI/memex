import Foundation
import Testing

@testable import MemexDaemonCore

@Suite struct SpanTrackerTests {
    private func identity(
        app: String = "com.apple.Terminal",
        name: String = "Terminal",
        title: String = "zsh",
        context: String = "memex",
        idle: Bool = false
    ) -> SpanTracker.Identity {
        SpanTracker.Identity(
            app: app,
            appName: name,
            windowTitle: title,
            contextKey: context,
            isIdle: idle
        )
    }

    @Test func initialUpdateStartsSpan() {
        let clock = ManualClock(1_000)
        let tracker = SpanTracker(now: clock.clock)

        let transition = tracker.update(identity: identity(), at: 1_000)

        #expect(transition.changed)
        #expect(transition.completed == nil)
        #expect(transition.started?.startTs == 1_000)
        #expect(transition.started?.endTs == 1_000)
        #expect(transition.started?.app == "com.apple.Terminal")
        #expect(tracker.hasActiveSpan)
    }

    @Test func sameIdentityIsNoOp() {
        let clock = ManualClock(1_000)
        let tracker = SpanTracker(now: clock.clock)

        _ = tracker.update(identity: identity(), at: 1_000)
        clock.advance(5_000)
        let transition = tracker.update(identity: identity(), at: 6_000)

        #expect(!transition.changed)
        #expect(transition.completed == nil)
        #expect(transition.started == nil)
        #expect(tracker.snapshot()?.endTs == 6_000)
    }

    @Test func focusChangeClosesSpanAndStartsNewOne() {
        let clock = ManualClock(1_000)
        let tracker = SpanTracker(now: clock.clock)

        _ = tracker.update(identity: identity(), at: 1_000)
        tracker.pulse()
        tracker.pulse()
        let transition = tracker.update(
            identity: identity(app: "com.google.Chrome", name: "Chrome", title: "GitHub", context: "github.com"),
            at: 4_000
        )

        let completed = transition.completed
        #expect(completed != nil)
        #expect(completed?.startTs == 1_000)
        #expect(completed?.endTs == 4_000)
        #expect(abs((completed?.durationSec ?? 0) - 3.0) < 0.0001)
        #expect(completed?.app == "com.apple.Terminal")
        #expect(completed?.inputEvents == 2)

        #expect(transition.started?.app == "com.google.Chrome")
        #expect(transition.started?.startTs == 4_000)
        #expect(tracker.snapshot(at: 6_000)?.endTs == 6_000)
    }

    @Test func windowTitleChangeClosesSpan() {
        let clock = ManualClock(10_000)
        let tracker = SpanTracker(now: clock.clock)

        _ = tracker.update(identity: identity(title: "one"), at: 10_000)
        let transition = tracker.update(identity: identity(title: "two"), at: 15_500)

        #expect(transition.completed?.windowTitle == "one")
        #expect(transition.completed?.endTs == 15_500)
        #expect(transition.started?.windowTitle == "two")
    }

    @Test func idleTransitionClosesSpan() {
        let clock = ManualClock(0)
        let tracker = SpanTracker(now: clock.clock)

        _ = tracker.update(identity: identity(), at: 0)
        let transition = tracker.update(identity: identity(title: "", idle: true), at: 60_000)

        #expect(transition.completed?.isIdle == false)
        #expect(abs((transition.completed?.durationSec ?? 0) - 60.0) < 0.0001)
        #expect(transition.started?.isIdle == true)
        #expect(tracker.snapshot()?.isIdle == true)
    }

    @Test func whitespaceNormalizationPreventsChurn() {
        let clock = ManualClock(0)
        let tracker = SpanTracker(now: clock.clock)

        _ = tracker.update(identity: identity(title: "  Editor\n  file.swift  "), at: 0)
        let transition = tracker.update(identity: identity(title: "Editor file.swift"), at: 1_000)

        #expect(!transition.changed)
        #expect(transition.completed == nil)
    }

    @Test func clockSkewIsClampedToZeroDuration() {
        let clock = ManualClock(1_000)
        let tracker = SpanTracker(now: clock.clock)

        _ = tracker.update(identity: identity(), at: 1_000)
        let span = tracker.finish(at: 200)

        #expect(span?.endTs == 1_000)
        #expect(span?.durationSec == 0)
    }

    @Test func finishReturnsSpanOnce() {
        let clock = ManualClock(1_000)
        let tracker = SpanTracker(now: clock.clock)

        _ = tracker.update(identity: identity(), at: 1_000)
        tracker.pulse()

        let finished = tracker.finish(at: 2_500)
        #expect(finished?.endTs == 2_500)
        #expect(abs((finished?.durationSec ?? 0) - 1.5) < 0.0001)
        #expect(finished?.inputEvents == 1)
        #expect(!tracker.hasActiveSpan)
        #expect(tracker.finish(at: 3_000) == nil)
        #expect(tracker.snapshot() == nil)
    }

    @Test func pulseWithoutSpanIsIgnored() {
        let clock = ManualClock(0)
        let tracker = SpanTracker(now: clock.clock)
        tracker.pulse(5)
        #expect(tracker.snapshot() == nil)
    }

    @Test func snapshotDoesNotEndSpan() {
        let clock = ManualClock(1_000)
        let tracker = SpanTracker(now: clock.clock)

        _ = tracker.update(identity: identity(), at: 1_000)
        let snapshot = tracker.snapshot(at: 9_000)

        #expect(snapshot?.endTs == 9_000)
        #expect(tracker.hasActiveSpan)
        #expect(tracker.finish(at: 10_000)?.startTs == 1_000)
    }
}