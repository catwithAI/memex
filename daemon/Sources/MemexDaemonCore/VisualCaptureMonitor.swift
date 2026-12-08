import CoreGraphics
import Foundation

/// Captures deduplicated screenshots of Office/IM windows and stores them as
/// pending `media_frames` rows. OCR itself happens later in `OCRWorker`.
///
/// Capture is event-triggered:
/// - entering a matched app / switching window title debounces, then captures;
/// - staying in the same window while actively interacting (idle < 5 s)
///   captures at most every `activeHeartbeatSec`, respecting `minIntervalSec`.
///
/// A 64-bit dHash is compared against the previous frame for the same
/// `(app, windowTitle)`; visually identical frames are discarded before any
/// file or database write.
public final class VisualCaptureMonitor: @unchecked Sendable {
    public typealias Clock = @Sendable () -> Int64

    private struct WindowKey: Hashable, Sendable {
        let app: String
        let title: String
    }

    private let store: SQLiteStore
    private let config: VisualCaptureConfig
    private let dataDirectory: URL
    private let capturer: WindowCapturing
    private let now: Clock
    private let log: DaemonLog?

    private let queue: DispatchQueue
    private let queueKey = DispatchSpecificKey<Void>()
    private let statsLock = NSLock()

    private var started = false
    private var activeKey: WindowKey?
    private var activePID: pid_t = 0
    private var lastAttemptAt: [WindowKey: Int64] = [:]
    private var lastAnyAttemptAt: Int64 = 0
    private var lastHashes: [WindowKey: UInt64] = [:]
    private var pendingWork: DispatchWorkItem?
    private var frameSequence = 0

    private var savedFrameCountValue = 0
    private var discardedFrameCountValue = 0

    public init(
        store: SQLiteStore,
        config: VisualCaptureConfig,
        dataDirectory: URL,
        capturer: WindowCapturing = ScreenCaptureWindowCapturer(),
        now: @escaping Clock = { RawEvent.nowMilliseconds() },
        log: DaemonLog? = nil
    ) {
        self.store = store
        self.config = config
        self.dataDirectory = dataDirectory
        self.capturer = capturer
        self.now = now
        self.log = log
        self.queue = DispatchQueue(label: "com.memex.daemon.visual-capture", qos: .utility)
        self.queue.setSpecific(key: queueKey, value: ())
    }

    public var savedFrameCount: Int {
        statsLock.lock()
        defer { statsLock.unlock() }
        return savedFrameCountValue
    }

    public var discardedFrameCount: Int {
        statsLock.lock()
        defer { statsLock.unlock() }
        return discardedFrameCountValue
    }

    // MARK: - Lifecycle

    public func start() {
        runOnQueue {
            guard !started else { return }
            started = true
            log?.info(
                "visual capture enabled for: \(config.aliases.joined(separator: ", "))"
            )
        }
    }

    public func stop() {
        runOnQueue {
            started = false
            cancelPendingWork()
            activeKey = nil
            activePID = 0
        }
    }

    // MARK: - Focus samples

    /// Called by `WorkspaceMonitor` for every focus poll.
    public func handleFocusSample(_ sample: FocusSample) {
        queue.async { [weak self] in
            self?.process(sample)
        }
    }

    private func process(_ sample: FocusSample) {
        guard started else { return }

        guard config.enabled,
              let alias = config.matchApp(bundleID: sample.bundleID)
        else {
            cancelPendingWork()
            activeKey = nil
            activePID = 0
            return
        }

        let key = WindowKey(app: sample.bundleID, title: sample.windowTitle)
        let changed = key != activeKey
        activeKey = key
        activePID = sample.pid

        let timestamp = now()

        if changed {
            cancelPendingWork()
            lastAttemptAt[key] = 0

            let minIntervalMs = Int64(config.minIntervalSec * 1000)
            let remainingMinInterval = max(0, minIntervalMs - (timestamp - lastAnyAttemptAt))
            let delayMs = max(Int64(config.debounceSec * 1000), remainingMinInterval)
            scheduleCapture(
                afterMs: delayMs,
                key: key,
                pid: sample.pid,
                alias: alias,
                reason: "focus-change"
            )
            return
        }

        // Heartbeat only while the user is actively interacting.
        guard !sample.isIdle, sample.idleSeconds < 5.0 else { return }

        let heartbeatMs = Int64(config.activeHeartbeatSec * 1000)
        let minIntervalMs = Int64(config.minIntervalSec * 1000)
        let sinceKeyAttempt = timestamp - (lastAttemptAt[key] ?? 0)
        let sinceAnyAttempt = timestamp - lastAnyAttemptAt
        guard sinceKeyAttempt >= heartbeatMs, sinceAnyAttempt >= minIntervalMs else {
            return
        }

        scheduleCapture(
            afterMs: 0,
            key: key,
            pid: sample.pid,
            alias: alias,
            reason: "heartbeat"
        )
    }

    // MARK: - Capture

    private func scheduleCapture(
        afterMs delay: Int64,
        key: WindowKey,
        pid: pid_t,
        alias: String,
        reason: String
    ) {
        pendingWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            self?.performCapture(key: key, pid: pid, alias: alias, reason: reason)
        }
        pendingWork = work
        let clampedDelay = max(0, min(delay, 3_600_000))
        let nanoseconds = Int(clampedDelay) * 1_000_000
        queue.asyncAfter(deadline: .now() + .nanoseconds(nanoseconds), execute: work)
    }

    private func performCapture(key: WindowKey, pid: pid_t, alias: String, reason: String) {
        guard started, activeKey == key else { return }

        let timestamp = now()
        lastAttemptAt[key] = timestamp
        lastAnyAttemptAt = timestamp

        guard let image = capturer.captureActiveWindow(pid: pid) else {
            log?.debug("visual capture skipped for \(alias) (no image)")
            return
        }

        let hash = ImageHashing.dHash64(of: image)
        if let previous = lastHashes[key],
           ImageHashing.hammingDistance(previous, hash) <= config.dhashThreshold {
            incrementDiscarded()
            log?.debug("visual frame discarded as duplicate for \(alias) '\(key.title)'")
            return
        }

        guard let jpeg = ImageHashing.encodeJPEG(image: image, quality: config.jpegQuality) else {
            log?.warn("failed to encode visual frame for \(alias)")
            return
        }

        let path: String
        do {
            path = try mediaFilePath(for: timestamp)
            try jpeg.write(to: URL(fileURLWithPath: path), options: .atomic)
        } catch {
            log?.error("failed to write visual frame for \(alias): \(error)")
            return
        }

        do {
            let record = MediaFrameRecord(
                ts: timestamp,
                app: key.app,
                windowTitle: key.title,
                phash: ImageHashing.dHashHex(hash),
                filePath: path,
                ocrStatus: "pending"
            )
            _ = try store.insertMediaFrame(record)
            lastHashes[key] = hash
            incrementSaved()
            log?.debug(
                "visual frame saved for \(alias) '\(key.title)' reason=\(reason) "
                    + "bytes=\(jpeg.count)"
            )
        } catch {
            // Do not leave an orphan file when the DB insert fails.
            try? FileManager.default.removeItem(atPath: path)
            log?.error("failed to insert visual frame for \(alias): \(error)")
        }
    }

    private func mediaFilePath(for timestamp: Int64) throws -> String {
        let date = Date(timeIntervalSince1970: Double(timestamp) / 1000.0)
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = TimeZone.current
        formatter.dateFormat = "yyyy-MM-dd"
        let day = formatter.string(from: date)

        let directory = dataDirectory
            .appendingPathComponent("media", isDirectory: true)
            .appendingPathComponent(day, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)

        var candidate: URL
        repeat {
            frameSequence += 1
            candidate = directory.appendingPathComponent(
                "\(timestamp)_\(String(format: "%03d", frameSequence)).jpg"
            )
        } while FileManager.default.fileExists(atPath: candidate.path)

        return candidate.path
    }

    private func incrementSaved() {
        statsLock.lock()
        savedFrameCountValue += 1
        statsLock.unlock()
    }

    private func incrementDiscarded() {
        statsLock.lock()
        discardedFrameCountValue += 1
        statsLock.unlock()
    }

    private func cancelPendingWork() {
        pendingWork?.cancel()
        pendingWork = nil
    }

    private func runOnQueue<T>(_ body: () throws -> T) rethrows -> T {
        if DispatchQueue.getSpecific(key: queueKey) != nil {
            return try body()
        }
        return try queue.sync(execute: body)
    }
}