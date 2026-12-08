import Foundation

/// Coalesces consecutive focus states into in-memory activity spans.
///
/// A span is closed (and returned to the caller) whenever the identity changes:
/// app switch, window-title change, or an idle/active transition.
public final class SpanTracker: @unchecked Sendable {
    public typealias Clock = @Sendable () -> Int64

    /// Everything that distinguishes one activity span from the next.
    public struct Identity: Equatable, Sendable {
        public var app: String
        public var appName: String
        public var windowTitle: String
        public var contextKey: String
        public var isIdle: Bool

        public init(
            app: String,
            appName: String = "",
            windowTitle: String = "",
            contextKey: String = "",
            isIdle: Bool = false
        ) {
            self.app = app
            self.appName = appName
            self.windowTitle = Self.normalize(windowTitle)
            self.contextKey = contextKey
            self.isIdle = isIdle
        }

        static func normalize(_ title: String) -> String {
            title.split(whereSeparator: { $0.isWhitespace }).joined(separator: " ")
        }
    }

    public struct Transition: Equatable, Sendable {
        /// Span that just ended, if the identity changed.
        public var completed: ActivitySpan?
        /// Snapshot of the span that started (zero-length at birth).
        public var started: ActivitySpan?
        public var changed: Bool
    }

    private let lock = NSLock()
    private let now: Clock
    private var current: OpenSpan?

    private struct OpenSpan {
        var identity: Identity
        var startTs: Int64
        var inputEvents: Int

        func snapshot(endTs: Int64) -> ActivitySpan {
            let clampedEnd = max(endTs, startTs)
            return ActivitySpan(
                startTs: startTs,
                endTs: clampedEnd,
                app: identity.app,
                appName: identity.appName,
                windowTitle: identity.windowTitle,
                contextKey: identity.contextKey,
                isIdle: identity.isIdle,
                inputEvents: inputEvents
            )
        }
    }

    public init(now: @escaping Clock = { RawEvent.nowMilliseconds() }) {
        self.now = now
    }

    /// Applies a new focus state. Returns the span that ended (if the state
    /// changed) and a snapshot of the newly started span.
    public func update(identity: Identity, at timestamp: Int64? = nil) -> Transition {
        let ts = timestamp ?? now()
        lock.lock()
        defer { lock.unlock() }

        guard let open = current else {
            let started = OpenSpan(identity: identity, startTs: ts, inputEvents: 0)
            current = started
            return Transition(completed: nil, started: started.snapshot(endTs: ts), changed: true)
        }

        if open.identity == identity {
            return Transition(completed: nil, started: nil, changed: false)
        }

        let completed = open.snapshot(endTs: max(ts, open.startTs))
        let started = OpenSpan(identity: identity, startTs: max(ts, open.startTs), inputEvents: 0)
        current = started
        return Transition(
            completed: completed,
            started: started.snapshot(endTs: ts),
            changed: true
        )
    }

    /// Records a lightweight activity pulse in the active span.
    public func pulse(_ count: Int = 1) {
        guard count > 0 else { return }
        lock.lock()
        defer { lock.unlock() }
        current?.inputEvents += count
    }

    /// Non-destructive snapshot of the active span, clipped at `timestamp`.
    public func snapshot(at timestamp: Int64? = nil) -> ActivitySpan? {
        let ts = timestamp ?? now()
        lock.lock()
        defer { lock.unlock() }
        return current?.snapshot(endTs: ts)
    }

    /// Ends the active span and returns it.
    public func finish(at timestamp: Int64? = nil) -> ActivitySpan? {
        let ts = timestamp ?? now()
        lock.lock()
        defer { lock.unlock() }
        guard let open = current else { return nil }
        current = nil
        return open.snapshot(endTs: ts)
    }

    public var hasActiveSpan: Bool {
        lock.lock()
        defer { lock.unlock() }
        return current != nil
    }
}