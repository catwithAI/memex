import AppKit
import Foundation

/// Polls the general pasteboard change counter and emits `clipboard_copy`
/// events for plain-text copies (truncated to 32KB of UTF-8).
public final class ClipboardMonitor: @unchecked Sendable {
    public typealias Clock = @Sendable () -> Int64
    public typealias ChangeCountProvider = @Sendable () -> Int
    public typealias TextProvider = @Sendable () -> String?
    public typealias FrontmostProvider = @Sendable () -> FrontmostApp?

    public static let defaultMaxBytes = 32 * 1024

    public struct FrontmostApp: Equatable, Sendable {
        public var name: String
        public var bundleID: String

        public init(name: String, bundleID: String) {
            self.name = name
            self.bundleID = bundleID
        }
    }

    private let buffer: EventBuffer
    private let interval: TimeInterval
    private let maxBytes: Int
    private let now: Clock
    private let changeCountProvider: ChangeCountProvider
    private let textProvider: TextProvider
    private let frontmostProvider: FrontmostProvider
    private let log: DaemonLog?

    private let queue: DispatchQueue
    private let queueKey = DispatchSpecificKey<Void>()

    private var timer: DispatchSourceTimer?
    private var lastChangeCount: Int?
    private var started = false

    public init(
        buffer: EventBuffer,
        interval: TimeInterval = 1.5,
        maxBytes: Int = ClipboardMonitor.defaultMaxBytes,
        now: @escaping Clock = { RawEvent.nowMilliseconds() },
        log: DaemonLog? = nil,
        changeCountProvider: @escaping ChangeCountProvider = { NSPasteboard.general.changeCount },
        textProvider: @escaping TextProvider = { NSPasteboard.general.string(forType: .string) },
        frontmostProvider: @escaping FrontmostProvider = {
            guard let app = NSWorkspace.shared.frontmostApplication else { return nil }
            return FrontmostApp(
                name: app.localizedName ?? "",
                bundleID: app.bundleIdentifier ?? ""
            )
        }
    ) {
        self.buffer = buffer
        self.interval = max(0.1, interval)
        self.maxBytes = max(0, maxBytes)
        self.now = now
        self.log = log
        self.changeCountProvider = changeCountProvider
        self.textProvider = textProvider
        self.frontmostProvider = frontmostProvider
        self.queue = DispatchQueue(label: "com.memex.daemon.clipboard", qos: .utility)
        self.queue.setSpecific(key: queueKey, value: ())
    }

    // MARK: - Lifecycle

    public func start() {
        runOnQueue {
            guard !started else { return }
            started = true
            lastChangeCount = changeCountProvider()

            let timer = DispatchSource.makeTimerSource(queue: queue)
            timer.schedule(
                deadline: .now() + interval,
                repeating: interval,
                leeway: .milliseconds(200)
            )
            timer.setEventHandler { [weak self] in self?.pollOnQueue() }
            self.timer = timer
            timer.resume()
        }
    }

    public func stop() {
        runOnQueue {
            started = false
            timer?.setEventHandler {}
            timer?.cancel()
            timer = nil
        }
    }

    /// Samples the pasteboard once. Public for tests and manual tooling.
    public func pollOnce() {
        runOnQueue { self.pollOnQueue() }
    }

    // MARK: - Sampling

    private func pollOnQueue() {
        let currentChangeCount = changeCountProvider()
        guard let previousCount = lastChangeCount else {
            lastChangeCount = currentChangeCount
            return
        }
        guard currentChangeCount != previousCount else { return }
        lastChangeCount = currentChangeCount

        guard let text = textProvider(), !text.isEmpty else { return }

        let (truncatedText, wasTruncated) = text.truncatedUTF8(maxBytes: maxBytes)
        let frontmost = frontmostProvider()
        let payload = JSONPayload.encode([
            "length": text.count,
            "frontmost_app": frontmost?.name ?? "",
            "truncated": wasTruncated
        ])

        buffer.append(
            RawEvent(
                ts: now(),
                source: "clipboard",
                eventType: "clipboard_copy",
                app: frontmost?.bundleID ?? "",
                contextKey: frontmost?.bundleID ?? "",
                textContent: truncatedText,
                payloadJSON: payload
            )
        )
        log?.debug("clipboard_copy \(truncatedText.count) chars (truncated=\(wasTruncated))")
    }

    private func runOnQueue<T>(_ body: () throws -> T) rethrows -> T {
        if DispatchQueue.getSpecific(key: queueKey) != nil {
            return try body()
        }
        return try queue.sync(execute: body)
    }
}