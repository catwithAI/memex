import CoreGraphics
import Foundation

/// Captures deduplicated visual context from Office/IM/Terminal windows.
///
/// Supports three switchable modes via `VisualCaptureConfig.mode`:
/// - `ax_ocr`: Screenpipe-style Accessibility tree extraction for standard apps
///   + ROI/full-window screenshot & Apple Vision OCR fallback.
/// - `vlm`: Dayflow-style periodic downscaled keyframes queued as `pending_vlm`
///   for multimodal VLM understanding in L1.
/// - `hybrid`: Both `ax_ocr` and periodic `vlm` keyframes.
///
/// For apps with a configured `cropRect` (e.g. `terminal` bottom input box ROI),
/// capture crops the ROI in memory before computing dHash and caches the latest
/// dirty ROI frame so both settled input and pre-submit frames (right before
/// Enter clears/jumps the prompt) are captured cleanly.
public final class VisualCaptureMonitor: @unchecked Sendable {
    public typealias Clock = @Sendable () -> Int64

    private struct WindowKey: Hashable, Sendable {
        let app: String
        let title: String
        let windowID: CGWindowID
    }

    private struct ROICacheEntry {
        let image: CGImage
        let hash: UInt64
        let ts: Int64
        let windowTitle: String
        var dirty: Bool
    }

    private let store: SQLiteStore
    private let config: VisualCaptureConfig
    private let dataDirectory: URL
    private let capturer: WindowCapturing
    private let axExtractor: AccessibilityTextExtracting
    private let deduplicator: OCRTextDeduplicator
    private let now: Clock
    private let log: DaemonLog?

    private let queue: DispatchQueue
    private let queueKey = DispatchSpecificKey<Void>()
    private let statsLock = NSLock()

    private var started = false
    private var activeSampleKey: WindowKey?
    private var activeAlias: String?
    private var activePID: pid_t = 0
    private var lastAttemptAt: [WindowKey: Int64] = [:]
    private var lastAnyAttemptAt: Int64 = 0
    private var lastVLMAttemptAt: Int64 = 0
    private var lastHashes: [WindowKey: UInt64] = [:]
    private var lastVLMHashes: [WindowKey: UInt64] = [:]
    private var roiCache: [WindowKey: ROICacheEntry] = [:]
    private var pendingWork: DispatchWorkItem?
    private var frameSequence = 0

    private var savedFrameCountValue = 0
    private var discardedFrameCountValue = 0

    public init(
        store: SQLiteStore,
        config: VisualCaptureConfig,
        dataDirectory: URL,
        capturer: WindowCapturing = ScreenCaptureWindowCapturer(),
        axExtractor: AccessibilityTextExtracting = AppleAccessibilityTextExtractor(),
        deduplicator: OCRTextDeduplicator = OCRTextDeduplicator(),
        now: @escaping Clock = { RawEvent.nowMilliseconds() },
        log: DaemonLog? = nil
    ) {
        self.store = store
        self.config = config
        self.dataDirectory = dataDirectory
        self.capturer = capturer
        self.axExtractor = axExtractor
        self.deduplicator = deduplicator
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
                "visual capture enabled (mode=\(config.mode.rawValue)) for: "
                    + "\(config.aliases.joined(separator: ", "))"
            )
        }
    }

    public func stop() {
        runOnQueue {
            flushAllDirtyROICaches()
            started = false
            cancelPendingWork()
            activeSampleKey = nil
            activeAlias = nil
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
            flushAllDirtyROICaches()
            cancelPendingWork()
            activeSampleKey = nil
            activeAlias = nil
            activePID = 0
            return
        }

        let sampleKey = WindowKey(app: sample.bundleID, title: sample.windowTitle, windowID: 0)
        let changed = sampleKey != activeSampleKey
        if changed {
            flushAllDirtyROICaches()
        }
        activeSampleKey = sampleKey
        activeAlias = alias
        activePID = sample.pid

        let timestamp = now()
        let isROIApp = config.cropRects[alias] != nil

        if changed {
            cancelPendingWork()
            lastAttemptAt[sampleKey] = 0

            let minIntervalMs = Int64(config.minIntervalSec * 1000)
            let remainingMinInterval = max(0, minIntervalMs - (timestamp - lastAnyAttemptAt))
            let delayMs = max(Int64(config.debounceSec * 1000), remainingMinInterval)
            scheduleCapture(
                afterMs: delayMs,
                sampleKey: sampleKey,
                pid: sample.pid,
                alias: alias,
                reason: "focus-change"
            )
            return
        }

        // Heartbeat only while the user is actively interacting.
        guard !sample.isIdle, sample.idleSeconds < 5.0 else { return }

        let heartbeatSec = (isROIApp && config.mode.includesAxOcr)
            ? min(config.activeHeartbeatSec, config.roiProbeIntervalSec)
            : config.activeHeartbeatSec
        let minIntervalSec = (isROIApp && config.mode.includesAxOcr)
            ? min(config.minIntervalSec, config.roiProbeIntervalSec)
            : config.minIntervalSec

        let heartbeatMs = Int64(heartbeatSec * 1000)
        let minIntervalMs = Int64(minIntervalSec * 1000)
        let sinceKeyAttempt = timestamp - (lastAttemptAt[sampleKey] ?? 0)
        let sinceAnyAttempt = timestamp - lastAnyAttemptAt
        guard sinceKeyAttempt >= heartbeatMs, sinceAnyAttempt >= minIntervalMs else {
            return
        }

        scheduleCapture(
            afterMs: 0,
            sampleKey: sampleKey,
            pid: sample.pid,
            alias: alias,
            reason: isROIApp ? "roi-probe" : "heartbeat"
        )
    }

    // MARK: - Capture

    private func scheduleCapture(
        afterMs delay: Int64,
        sampleKey: WindowKey,
        pid: pid_t,
        alias: String,
        reason: String
    ) {
        pendingWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            self?.performCapture(sampleKey: sampleKey, pid: pid, alias: alias, reason: reason)
        }
        pendingWork = work
        let clampedDelay = max(0, min(delay, 3_600_000))
        let nanoseconds = Int(clampedDelay) * 1_000_000
        queue.asyncAfter(deadline: .now() + .nanoseconds(nanoseconds), execute: work)
    }

    private func performCapture(
        sampleKey: WindowKey,
        pid: pid_t,
        alias: String,
        reason: String
    ) {
        guard started, activeSampleKey == sampleKey else { return }

        let timestamp = now()
        lastAttemptAt[sampleKey] = timestamp
        lastAnyAttemptAt = timestamp

        let cropRect = config.cropRects[alias]
        var axSucceeded = false

        // 1. Screenpipe-style AX fast-path for non-ROI apps in ax_ocr/hybrid mode.
        if config.mode.includesAxOcr, config.axEnabled, cropRect == nil {
            axSucceeded = tryAccessibilityCapture(
                sampleKey: sampleKey,
                pid: pid,
                alias: alias,
                timestamp: timestamp
            )
        }

        let needScreenshotForOCR = config.mode.includesAxOcr && !axSucceeded
        let vlmIntervalMs = Int64(config.vlmIntervalSec * 1000)
        let needScreenshotForVLM = config.mode.includesVLM
            && (lastVLMAttemptAt == 0 || (timestamp - lastVLMAttemptAt) >= vlmIntervalMs)

        guard needScreenshotForOCR || needScreenshotForVLM else { return }

        guard let captured = capturer.captureActiveWindowDetails(pid: pid) else {
            log?.debug("visual capture skipped for \(alias) (no image)")
            return
        }

        let effectiveTitle = !captured.title.isEmpty ? captured.title : sampleKey.title
        let effectiveKey = WindowKey(
            app: sampleKey.app,
            title: effectiveTitle,
            windowID: captured.windowID
        )

        // 2. OCR / ROI capture path.
        if needScreenshotForOCR {
            if let cropRect {
                handleROICapture(
                    fullImage: captured.image,
                    cropRect: cropRect,
                    effectiveKey: effectiveKey,
                    alias: alias,
                    timestamp: timestamp,
                    reason: reason
                )
            } else {
                saveFrameIfChanged(
                    image: captured.image,
                    effectiveKey: effectiveKey,
                    alias: alias,
                    timestamp: timestamp,
                    reason: reason,
                    ocrStatus: "pending",
                    hashTable: &lastHashes
                )
            }
        }

        // 3. Dayflow-style VLM keyframe path.
        if needScreenshotForVLM {
            lastVLMAttemptAt = timestamp
            let scaled = downscaleImage(captured.image, maxWidth: config.vlmMaxWidth)
            saveFrameIfChanged(
                image: scaled,
                effectiveKey: effectiveKey,
                alias: alias,
                timestamp: timestamp,
                reason: "vlm-keyframe",
                ocrStatus: "pending_vlm",
                hashTable: &lastVLMHashes
            )
        }
    }

    private func tryAccessibilityCapture(
        sampleKey: WindowKey,
        pid: pid_t,
        alias: String,
        timestamp: Int64
    ) -> Bool {
        guard let extracted = axExtractor.extractFocusedWindowText(pid: pid),
              !extracted.lines.isEmpty
        else {
            return false
        }

        let effectiveTitle = !extracted.title.isEmpty ? extracted.title : sampleKey.title
        let newLines = deduplicator.newLines(
            app: sampleKey.app,
            windowTitle: effectiveTitle,
            lines: extracted.lines
        )
        guard !newLines.isEmpty else {
            incrementDiscarded()
            return true
        }

        let newText = newLines.joined(separator: "\n")
        let eventSource = alias == "terminal" ? "terminal" : "im"
        let payload = JSONPayload.encode([
            "app_alias": alias,
            "window_title": effectiveTitle,
            "char_count": newText.count,
            "capture_method": "accessibility"
        ])
        let event = RawEvent(
            ts: timestamp,
            source: eventSource,
            eventType: "ax_text",
            app: sampleKey.app,
            contextKey: effectiveTitle,
            textContent: newText,
            payloadJSON: payload
        )
        do {
            try store.insert(events: [event])
            incrementSaved()
            log?.debug(
                "ax text saved for \(alias) '\(effectiveTitle)' chars=\(newText.count)"
            )
            return true
        } catch {
            log?.error("failed to insert ax_text event for \(alias): \(error)")
            return false
        }
    }

    /// Crops the ROI (e.g. terminal bottom input box), caches active edits, and
    /// persists settled or pre-submit frames so Enter-cleared prompts aren't lost.
    private func handleROICapture(
        fullImage: CGImage,
        cropRect: CropRect,
        effectiveKey: WindowKey,
        alias: String,
        timestamp: Int64,
        reason: String
    ) {
        let roiImage = cropRect.crop(fullImage)
        let roiHash = ImageHashing.dHash64(of: roiImage)

        guard let cached = roiCache[effectiveKey] else {
            // Initial capture for this window/tab: save immediately and seed cache.
            saveFrameIfChanged(
                image: roiImage,
                effectiveKey: effectiveKey,
                alias: alias,
                timestamp: timestamp,
                reason: reason,
                ocrStatus: "pending",
                hashTable: &lastHashes
            )
            roiCache[effectiveKey] = ROICacheEntry(
                image: roiImage,
                hash: roiHash,
                ts: timestamp,
                windowTitle: effectiveKey.title,
                dirty: false
            )
            return
        }

        let distFromCached = ImageHashing.hammingDistance(cached.hash, roiHash)
        let submitJumpThreshold = max(config.dhashThreshold * 2, 10)

        if distFromCached <= config.dhashThreshold {
            // Input stabilized: if we had unsaved edits, flush the settled ROI frame.
            if cached.dirty {
                saveFrameIfChanged(
                    image: cached.image,
                    effectiveKey: effectiveKey,
                    alias: alias,
                    timestamp: cached.ts,
                    reason: "roi-settled",
                    ocrStatus: "pending",
                    hashTable: &lastHashes
                )
                roiCache[effectiveKey]?.dirty = false
            } else {
                incrementDiscarded()
            }
            return
        }

        // ROI changed: if previous cached frame had unsaved edits and this frame
        // jumped sharply (e.g. user pressed Enter and prompt cleared/scrolled),
        // persist the pre-submit frame first!
        if cached.dirty && distFromCached >= submitJumpThreshold {
            saveFrameIfChanged(
                image: cached.image,
                effectiveKey: effectiveKey,
                alias: alias,
                timestamp: cached.ts,
                reason: "roi-pre-submit",
                ocrStatus: "pending",
                hashTable: &lastHashes
            )
        }

        roiCache[effectiveKey] = ROICacheEntry(
            image: roiImage,
            hash: roiHash,
            ts: timestamp,
            windowTitle: effectiveKey.title,
            dirty: true
        )
    }

    private func flushAllDirtyROICaches() {
        guard !roiCache.isEmpty else { return }
        let alias = activeAlias ?? "terminal"
        for (key, entry) in roiCache where entry.dirty {
            saveFrameIfChanged(
                image: entry.image,
                effectiveKey: key,
                alias: alias,
                timestamp: entry.ts,
                reason: "roi-flush",
                ocrStatus: "pending",
                hashTable: &lastHashes
            )
            roiCache[key]?.dirty = false
        }
    }

    private func saveFrameIfChanged(
        image: CGImage,
        effectiveKey: WindowKey,
        alias: String,
        timestamp: Int64,
        reason: String,
        ocrStatus: String,
        hashTable: inout [WindowKey: UInt64]
    ) {
        let hash = ImageHashing.dHash64(of: image)
        if let previous = hashTable[effectiveKey],
           ImageHashing.hammingDistance(previous, hash) <= config.dhashThreshold {
            incrementDiscarded()
            log?.debug("visual frame discarded as duplicate for \(alias) '\(effectiveKey.title)'")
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
                app: effectiveKey.app,
                windowTitle: effectiveKey.title,
                phash: ImageHashing.dHashHex(hash),
                filePath: path,
                ocrStatus: ocrStatus
            )
            _ = try store.insertMediaFrame(record)
            hashTable[effectiveKey] = hash
            incrementSaved()
            log?.debug(
                "visual frame saved for \(alias) '\(effectiveKey.title)' "
                    + "status=\(ocrStatus) reason=\(reason) bytes=\(jpeg.count)"
            )
        } catch {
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
