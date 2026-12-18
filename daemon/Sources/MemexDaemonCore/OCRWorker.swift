import CoreGraphics
import Foundation
import ImageIO

/// Processes pending `media_frames`: Apple Vision OCR, incremental text
/// deduplication, event insertion, and optional image deletion.
///
/// A background timer polls every `ocrPollIntervalSec`, but OCR only runs when
/// the machine is on AC power or the user has been idle long enough (or when
/// `ocrAlways`/`processPendingOnce(force: true)` overrides the gate).
public final class OCRWorker: @unchecked Sendable {
    private let store: SQLiteStore
    private let config: VisualCaptureConfig
    private let recognizer: OCRRecognizing
    private let powerProbe: PowerAndIdleProbe
    private let deduplicator: OCRTextDeduplicator
    private let dataDirectory: URL
    private let log: DaemonLog?

    private let queue: DispatchQueue
    private let queueKey = DispatchSpecificKey<Void>()

    private var timer: DispatchSourceTimer?
    private var started = false

    public init(
        store: SQLiteStore,
        config: VisualCaptureConfig,
        dataDirectory: URL,
        recognizer: OCRRecognizing = AppleVisionOCR(),
        powerProbe: PowerAndIdleProbe = .system,
        deduplicator: OCRTextDeduplicator = OCRTextDeduplicator(),
        log: DaemonLog? = nil
    ) {
        self.store = store
        self.config = config
        self.dataDirectory = dataDirectory
        self.recognizer = recognizer
        self.powerProbe = powerProbe
        self.deduplicator = deduplicator
        self.log = log
        self.queue = DispatchQueue(label: "com.memex.daemon.ocr-worker", qos: .background)
        self.queue.setSpecific(key: queueKey, value: ())
    }

    // MARK: - Lifecycle

    public func start() {
        runOnQueue {
            guard !started else { return }
            started = true

            let interval = max(0.1, config.ocrPollIntervalSec)
            let timer = DispatchSource.makeTimerSource(queue: queue)
            timer.schedule(
                deadline: .now() + interval,
                repeating: interval,
                leeway: .milliseconds(500)
            )
            timer.setEventHandler { [weak self] in
                self?.processOnQueue(force: false)
            }
            self.timer = timer
            timer.resume()

            log?.info(
                "ocr worker started: interval=\(interval)s batch=\(config.ocrBatchSize) "
                    + "idle_threshold=\(config.ocrIdleThresholdSec)s always=\(config.ocrAlways)"
            )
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

    // MARK: - Processing

    /// Synchronously processes pending frames. `force` bypasses the power/idle
    /// gate so `/v1/ocr/flush` can run on demand.
    @discardableResult
    public func processPendingOnce(force: Bool = false) -> Int {
        runOnQueue {
            processOnQueue(force: force)
        }
    }

    @discardableResult
    private func processOnQueue(force: Bool) -> Int {
        guard force || shouldRunOCR() else { return 0 }

        let frames: [StoredMediaFrame]
        do {
            frames = try store.pendingMediaFrames(limit: config.ocrBatchSize)
        } catch {
            log?.error("failed to fetch pending media frames: \(error)")
            return 0
        }

        var processed = 0
        for frame in frames {
            if process(frame) {
                processed += 1
            }
        }
        if processed > 0 {
            log?.debug("ocr processed \(processed) frame(s)")
        }
        return processed
    }

    private func shouldRunOCR() -> Bool {
        if config.ocrAlways {
            return true
        }
        let snapshot = powerProbe.snapshot()
        if snapshot.isOnACPower {
            return true
        }
        return snapshot.idleSeconds >= config.ocrIdleThresholdSec
    }

    private func process(_ frame: StoredMediaFrame) -> Bool {
        guard let image = loadImage(at: frame.filePath) else {
            log?.warn("media frame \(frame.id) image missing or unreadable: \(frame.filePath)")
            try? store.markMediaFrameFailed(id: frame.id, expired: false)
            return false
        }

        do {
            let recognized = try recognizer.recognizeText(in: image)
            let newLines = deduplicator.newLines(
                app: frame.app,
                windowTitle: frame.windowTitle,
                rawText: recognized
            )
            let newText = newLines.joined(separator: "\n")

            var event: RawEvent?
            if !newText.isEmpty {
                let alias = config.matchApp(bundleID: frame.app) ?? ""
                let payload = JSONPayload.encode([
                    "app_alias": alias,
                    "frame_id": Int(frame.id),
                    "window_title": frame.windowTitle,
                    "char_count": newText.count
                ])
                let matchedAlias = config.matchApp(bundleID: frame.app)
                let eventSource = matchedAlias == "terminal" ? "terminal" : "im"
                event = RawEvent(
                    ts: frame.ts,
                    source: eventSource,
                    eventType: "screen_ocr",
                    app: frame.app,
                    contextKey: frame.windowTitle,
                    textContent: newText,
                    payloadJSON: payload
                )
            }

            var expired = false
            if config.deleteAfterOCR {
                expired = deleteImage(at: frame.filePath)
            }

            try store.completeMediaFrameOCR(
                id: frame.id,
                ocrText: newText,
                expired: expired,
                event: event
            )
            return true
        } catch {
            log?.error("ocr failed for media frame \(frame.id): \(error)")
            try? store.markMediaFrameFailed(id: frame.id, expired: false)
            return false
        }
    }

    // MARK: - Files

    private func loadImage(at path: String) -> CGImage? {
        guard !path.isEmpty else { return nil }
        let url = URL(fileURLWithPath: path)
        guard let source = CGImageSourceCreateWithURL(url as CFURL, nil) else {
            return nil
        }
        return CGImageSourceCreateImageAtIndex(source, 0, nil)
    }

    /// Deletes the image and prunes its now-empty `YYYY-MM-DD` directory.
    private func deleteImage(at path: String) -> Bool {
        let fileManager = FileManager.default
        guard !path.isEmpty else { return true }

        if fileManager.fileExists(atPath: path) {
            do {
                try fileManager.removeItem(atPath: path)
            } catch {
                log?.warn("failed to delete media frame image \(path): \(error)")
                return false
            }
            removeEmptyDateDirectory(for: path)
        }
        return true
    }

    private func removeEmptyDateDirectory(for path: String) {
        let fileManager = FileManager.default
        let mediaRoot = dataDirectory
            .appendingPathComponent("media", isDirectory: true)
            .standardizedFileURL
        let directory = URL(fileURLWithPath: path)
            .deletingLastPathComponent()
            .standardizedFileURL

        guard directory.path.hasPrefix(mediaRoot.path + "/"),
              directory.path != mediaRoot.path
        else {
            return
        }

        guard let contents = try? fileManager.contentsOfDirectory(atPath: directory.path),
              contents.isEmpty
        else {
            return
        }
        try? fileManager.removeItem(at: directory)
    }

    private func runOnQueue<T>(_ body: () throws -> T) rethrows -> T {
        if DispatchQueue.getSpecific(key: queueKey) != nil {
            return try body()
        }
        return try queue.sync(execute: body)
    }
}