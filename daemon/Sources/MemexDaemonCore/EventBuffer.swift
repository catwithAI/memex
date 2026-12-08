import Foundation

public struct FlushResult: Equatable, Sendable {
    public var events: Int
    public var spans: Int

    public init(events: Int = 0, spans: Int = 0) {
        self.events = events
        self.spans = spans
    }

    public var total: Int { events + spans }
    public var isEmpty: Bool { total == 0 }
}

/// Thread-safe in-memory queue in front of `SQLiteStore`.
///
/// Events are flushed:
/// - every `flushInterval` seconds (timer), or
/// - as soon as `threshold` events are buffered, or
/// - immediately when `flushNow()`/`shutdown()` is called.
public final class EventBuffer: @unchecked Sendable {
    public static let defaultThreshold = 50

    private let store: SQLiteStore
    private let flushInterval: TimeInterval
    private let threshold: Int
    private let onError: (@Sendable (Error) -> Void)?

    private let queue: DispatchQueue
    private let queueKey = DispatchSpecificKey<Void>()
    private let lock = NSLock()

    private var pendingEvents: [RawEvent] = []
    private var pendingSpans: [ActivitySpan] = []
    private var timer: DispatchSourceTimer?
    private var started = false
    private var closed = false
    private var flushScheduled = false

    public init(
        store: SQLiteStore,
        flushInterval: TimeInterval = Configuration.defaultFlushInterval,
        threshold: Int = EventBuffer.defaultThreshold,
        onError: (@Sendable (Error) -> Void)? = nil
    ) {
        self.store = store
        self.flushInterval = max(0.05, flushInterval)
        self.threshold = max(1, threshold)
        self.onError = onError
        self.queue = DispatchQueue(label: "com.memex.daemon.event-buffer", qos: .utility)
        self.queue.setSpecific(key: queueKey, value: ())
    }

    // MARK: - Buffer state

    public var bufferedEventCount: Int {
        lock.lock()
        defer { lock.unlock() }
        return pendingEvents.count
    }

    public var bufferedSpanCount: Int {
        lock.lock()
        defer { lock.unlock() }
        return pendingSpans.count
    }

    public var bufferedCount: Int {
        lock.lock()
        defer { lock.unlock() }
        return pendingEvents.count + pendingSpans.count
    }

    public var isClosed: Bool {
        lock.lock()
        defer { lock.unlock() }
        return closed
    }

    // MARK: - Appending

    public func append(_ event: RawEvent) {
        append(contentsOf: [event])
    }

    public func append(contentsOf events: [RawEvent]) {
        guard !events.isEmpty else { return }
        var shouldFlush = false
        lock.lock()
        if !closed {
            pendingEvents.append(contentsOf: events)
            if pendingEvents.count >= threshold, !flushScheduled {
                flushScheduled = true
                shouldFlush = true
            }
        }
        lock.unlock()
        if shouldFlush {
            queue.async { [weak self] in self?.flushOnQueue() }
        }
    }

    public func appendSpan(_ span: ActivitySpan) {
        lock.lock()
        guard !closed else {
            lock.unlock()
            return
        }
        pendingSpans.append(span)
        let shouldFlush = !flushScheduled
        if shouldFlush {
            flushScheduled = true
        }
        lock.unlock()

        if shouldFlush {
            // Spans are low-volume and valuable: flush them promptly instead of
            // waiting for the timer.
            queue.async { [weak self] in self?.flushOnQueue() }
        }
    }

    // MARK: - Lifecycle

    public func start() {
        lock.lock()
        if started || closed {
            lock.unlock()
            return
        }
        started = true
        lock.unlock()

        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(
            deadline: .now() + flushInterval,
            repeating: flushInterval,
            leeway: .milliseconds(250)
        )
        timer.setEventHandler { [weak self] in
            self?.flushOnQueue()
        }
        lock.lock()
        self.timer = timer
        lock.unlock()
        timer.resume()
    }

    public func stop() {
        lock.lock()
        let timer = self.timer
        self.timer = nil
        started = false
        lock.unlock()
        timer?.setEventHandler {}
        timer?.cancel()
    }

    /// Stops the timer and performs one final synchronous flush. Idempotent.
    public func shutdown() {
        lock.lock()
        if closed {
            lock.unlock()
            return
        }
        closed = true
        let timer = self.timer
        self.timer = nil
        started = false
        lock.unlock()

        timer?.setEventHandler {}
        timer?.cancel()
        runOnQueue { _ = self.flushOnQueue() }
    }

    /// Synchronously drains the buffer into SQLite.
    @discardableResult
    public func flushNow() -> FlushResult {
        var result = FlushResult()
        runOnQueue { result = self.flushOnQueue() }
        return result
    }

    // MARK: - Flushing

    @discardableResult
    private func flushOnQueue() -> FlushResult {
        lock.lock()
        let events = pendingEvents
        let spans = pendingSpans
        pendingEvents.removeAll(keepingCapacity: true)
        pendingSpans.removeAll(keepingCapacity: true)
        flushScheduled = false
        lock.unlock()

        guard !events.isEmpty || !spans.isEmpty else { return FlushResult() }

        do {
            try store.insert(events: events, spans: spans)
            return FlushResult(events: events.count, spans: spans.count)
        } catch {
            // Put the batch back in front so a later flush retries it.
            lock.lock()
            pendingEvents.insert(contentsOf: events, at: 0)
            pendingSpans.insert(contentsOf: spans, at: 0)
            lock.unlock()
            onError?(error)
            return FlushResult()
        }
    }

    private func runOnQueue<T>(_ body: () -> T) -> T {
        if DispatchQueue.getSpecific(key: queueKey) != nil {
            return body()
        }
        return queue.sync(execute: body)
    }
}