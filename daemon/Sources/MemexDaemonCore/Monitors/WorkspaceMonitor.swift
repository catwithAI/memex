import AppKit
import ApplicationServices
import CoreGraphics
import Foundation

/// One focus poll, forwarded to optional visual-capture consumers.
public struct FocusSample: Equatable, Sendable {
    public var bundleID: String
    public var appName: String
    public var pid: pid_t
    public var windowTitle: String
    public var idleSeconds: TimeInterval
    public var isIdle: Bool

    public init(
        bundleID: String,
        appName: String,
        pid: pid_t,
        windowTitle: String,
        idleSeconds: TimeInterval,
        isIdle: Bool
    ) {
        self.bundleID = bundleID
        self.appName = appName
        self.pid = pid
        self.windowTitle = windowTitle
        self.idleSeconds = idleSeconds
        self.isIdle = isIdle
    }
}

/// Observes macOS application focus, window titles and system idle time, and
/// turns them into `app_focus` events plus coalesced `activity_spans`.
///
/// Window titles require Accessibility permission; without it the monitor still
/// reports app focus with an empty title.
public final class WorkspaceMonitor: @unchecked Sendable {
    public typealias Clock = @Sendable () -> Int64

    private let tracker: SpanTracker
    private let buffer: EventBuffer
    private let idleThreshold: TimeInterval
    private let pollInterval: TimeInterval
    private let now: Clock
    private let log: DaemonLog?
    private let onFocusSample: (@Sendable (FocusSample) -> Void)?

    private let queue: DispatchQueue
    private let queueKey = DispatchSpecificKey<Void>()
    private let lock = NSLock()

    private var timer: DispatchSourceTimer?
    private var workspaceObservers: [NSObjectProtocol] = []
    private var distributedObservers: [NSObjectProtocol] = []
    private var lastFocusKey: String?
    private var screenLocked = false
    private var started = false

    private static let lockScreenBundleIDs: Set<String> = [
        "com.apple.loginwindow",
        "com.apple.screensaver.engine"
    ]
    private static let lockScreenAppNames: Set<String> = [
        "loginwindow",
        "screensaverengine"
    ]

    /// Returns `true` for macOS lock-screen / screen-saver processes that
    /// should never be recorded as user activity.
    public static func isLockScreenApp(bundleID: String, appName: String = "") -> Bool {
        let normalizedBundle = bundleID.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if !normalizedBundle.isEmpty && lockScreenBundleIDs.contains(normalizedBundle) {
            return true
        }
        let normalizedName = appName.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if !normalizedName.isEmpty && lockScreenAppNames.contains(normalizedName) {
            return true
        }
        return false
    }

    public init(
        tracker: SpanTracker,
        buffer: EventBuffer,
        idleThreshold: TimeInterval = 300,
        pollInterval: TimeInterval = 2.0,
        now: @escaping Clock = { RawEvent.nowMilliseconds() },
        log: DaemonLog? = nil,
        onFocusSample: (@Sendable (FocusSample) -> Void)? = nil
    ) {
        self.tracker = tracker
        self.buffer = buffer
        self.idleThreshold = max(5, idleThreshold)
        self.pollInterval = max(0.25, pollInterval)
        self.now = now
        self.log = log
        self.onFocusSample = onFocusSample
        self.queue = DispatchQueue(label: "com.memex.daemon.workspace", qos: .utility)
        self.queue.setSpecific(key: queueKey, value: ())
    }

    // MARK: - Lifecycle

    public func start() {
        runOnQueue {
            guard !started else { return }
            started = true
            registerObservers()
            startTimer()
            refresh()
        }
    }

    public func stop() {
        let wsTokens = workspaceObservers
        workspaceObservers.removeAll()
        let wsCenter = NSWorkspace.shared.notificationCenter
        for token in wsTokens {
            wsCenter.removeObserver(token)
        }

        let distTokens = distributedObservers
        distributedObservers.removeAll()
        let distCenter = DistributedNotificationCenter.default()
        for token in distTokens {
            distCenter.removeObserver(token)
        }

        runOnQueue {
            started = false
            screenLocked = false
            timer?.setEventHandler {}
            timer?.cancel()
            timer = nil
            if let span = tracker.finish() {
                buffer.appendSpan(span)
            }
            lastFocusKey = nil
        }
    }

    private func registerObservers() {
        let center = NSWorkspace.shared.notificationCenter
        let activation = center.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification,
            object: nil,
            queue: nil
        ) { [weak self] _ in
            guard let self else { return }
            self.queue.async { self.refresh() }
        }
        let screensSleep = center.addObserver(
            forName: NSWorkspace.screensDidSleepNotification,
            object: nil,
            queue: nil
        ) { [weak self] _ in
            guard let self else { return }
            self.queue.async { self.handleScreenLocked() }
        }
        let willSleep = center.addObserver(
            forName: NSWorkspace.willSleepNotification,
            object: nil,
            queue: nil
        ) { [weak self] _ in
            guard let self else { return }
            self.queue.async { self.handleScreenLocked() }
        }
        let screensWake = center.addObserver(
            forName: NSWorkspace.screensDidWakeNotification,
            object: nil,
            queue: nil
        ) { [weak self] _ in
            guard let self else { return }
            self.queue.async { self.refresh() }
        }
        workspaceObservers.append(contentsOf: [activation, screensSleep, willSleep, screensWake])

        let distCenter = DistributedNotificationCenter.default()
        let locked = distCenter.addObserver(
            forName: Notification.Name("com.apple.screenIsLocked"),
            object: nil,
            queue: nil
        ) { [weak self] _ in
            guard let self else { return }
            self.queue.async { self.handleScreenLocked() }
        }
        let unlocked = distCenter.addObserver(
            forName: Notification.Name("com.apple.screenIsUnlocked"),
            object: nil,
            queue: nil
        ) { [weak self] _ in
            guard let self else { return }
            self.queue.async { self.handleScreenUnlocked() }
        }
        distributedObservers.append(contentsOf: [locked, unlocked])
    }

    private func handleScreenLocked() {
        guard started else { return }
        screenLocked = true
        pauseForScreenLock(at: now())
    }

    private func handleScreenUnlocked() {
        guard started else { return }
        screenLocked = false
        refresh()
    }

    private func pauseForScreenLock(at timestamp: Int64) {
        if let completed = tracker.finish(at: timestamp) {
            buffer.appendSpan(completed)
            log?.debug(
                "span closed on lock: \(completed.appName) '\(completed.windowTitle)' "
                    + "\(String(format: "%.1f", completed.durationSec))s"
            )
        }
        lastFocusKey = nil
    }

    private func startTimer() {
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(
            deadline: .now() + pollInterval,
            repeating: pollInterval,
            leeway: .milliseconds(250)
        )
        timer.setEventHandler { [weak self] in self?.refresh() }
        self.timer = timer
        timer.resume()
    }

    // MARK: - Sampling

    private func refresh() {
        guard started else { return }
        let timestamp = now()
        if screenLocked {
            pauseForScreenLock(at: timestamp)
            return
        }
        let workspace = NSWorkspace.shared
        guard let application = workspace.frontmostApplication else { return }

        let bundleID = application.bundleIdentifier ?? ""
        let appName = application.localizedName ?? bundleID
        if Self.isLockScreenApp(bundleID: bundleID, appName: appName) {
            pauseForScreenLock(at: timestamp)
            return
        }
        let title = Self.focusedWindowTitle(pid: application.processIdentifier)
        let idleSeconds = Self.systemIdleSeconds()
        let isIdle = idleSeconds >= idleThreshold

        onFocusSample?(
            FocusSample(
                bundleID: bundleID,
                appName: appName,
                pid: application.processIdentifier,
                windowTitle: title,
                idleSeconds: idleSeconds,
                isIdle: isIdle
            )
        )

        let identity = SpanTracker.Identity(
            app: bundleID.isEmpty ? appName : bundleID,
            appName: appName,
            windowTitle: isIdle ? "" : title,
            contextKey: bundleID,
            isIdle: isIdle
        )

        let transition = tracker.update(identity: identity, at: timestamp)
        if let completed = transition.completed {
            buffer.appendSpan(completed)
            log?.debug(
                "span closed: \(completed.appName) '\(completed.windowTitle)' "
                    + "\(String(format: "%.1f", completed.durationSec))s idle=\(completed.isIdle)"
            )
        }

        if isIdle {
            // Emit a fresh app_focus event when activity resumes.
            lastFocusKey = nil
        } else {
            tracker.pulse()
            let focusKey = "\(identity.app)\u{1F}\(identity.windowTitle)"
            if focusKey != lastFocusKey {
                lastFocusKey = focusKey
                emitFocus(identity: identity, timestamp: timestamp)
            }
        }
    }

    private func emitFocus(identity: SpanTracker.Identity, timestamp: Int64) {
        let payload = JSONPayload.encode([
            "app_name": identity.appName,
            "bundle_id": identity.app,
            "window_title": identity.windowTitle
        ])
        let text = [identity.appName, identity.windowTitle]
            .filter { !$0.isEmpty }
            .joined(separator: " ")
        buffer.append(
            RawEvent(
                ts: timestamp,
                source: "system",
                eventType: "app_focus",
                app: identity.app,
                contextKey: identity.contextKey,
                textContent: text,
                payloadJSON: payload
            )
        )
    }

    // MARK: - System probes

    /// Reads the focused window title through the Accessibility API, degrading
    /// gracefully when the daemon is not trusted.
    static func focusedWindowTitle(pid: pid_t) -> String {
        guard AXIsProcessTrusted() else { return "" }

        let application = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(application, 0.25)

        var windowReference: CFTypeRef?
        guard AXUIElementCopyAttributeValue(
            application,
            kAXFocusedWindowAttribute as CFString,
            &windowReference
        ) == .success, let windowReference,
            CFGetTypeID(windowReference) == AXUIElementGetTypeID()
        else {
            return ""
        }

        let window = windowReference as! AXUIElement
        AXUIElementSetMessagingTimeout(window, 0.25)

        var titleReference: CFTypeRef?
        guard AXUIElementCopyAttributeValue(
            window,
            kAXTitleAttribute as CFString,
            &titleReference
        ) == .success, let title = titleReference as? String
        else {
            return ""
        }
        return title
    }

    /// Seconds since the last combined-session HID event (`kCGAnyInputEventType`).
    static func systemIdleSeconds() -> TimeInterval {
        guard let anyInput = CGEventType(rawValue: ~0) else { return 0 }
        return CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: anyInput)
    }

    private func runOnQueue<T>(_ body: () throws -> T) rethrows -> T {
        if DispatchQueue.getSpecific(key: queueKey) != nil {
            return try body()
        }
        return try queue.sync(execute: body)
    }
}