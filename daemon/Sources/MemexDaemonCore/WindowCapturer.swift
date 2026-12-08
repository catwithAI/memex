import CoreGraphics
import Dispatch
import Foundation
import ScreenCaptureKit

/// Captures the active window of a target application.
public protocol WindowCapturing: Sendable {
    /// Returns the largest on-screen window owned by `pid`, or nil when the
    /// app/window is gone, permissions are missing, or capture failed.
    func captureActiveWindow(pid: pid_t) -> CGImage?
}

/// Closure-backed capturer used by tests.
public struct ClosureWindowCapturer: WindowCapturing {
    private let capture: @Sendable (pid_t) -> CGImage?

    public init(_ capture: @escaping @Sendable (pid_t) -> CGImage?) {
        self.capture = capture
    }

    public func captureActiveWindow(pid: pid_t) -> CGImage? {
        capture(pid)
    }
}

/// Convenience alias for the production ScreenCaptureKit capturer.
public typealias WindowCapturer = ScreenCaptureWindowCapturer

/// ScreenCaptureKit window capturer (macOS 14+, no external dependencies).
///
/// `SCShareableContent` and `SCScreenshotManager` are async-only, so the
/// synchronous monitor bridge waits on a semaphore with a hard timeout. A
/// missing Screen Recording permission is reported once and then silently
/// ignored; it must never crash or spam the log.
public final class ScreenCaptureWindowCapturer: WindowCapturing, @unchecked Sendable {
    private let log: DaemonLog?
    private let lock = NSLock()
    private var deniedLogged = false

    public init(log: DaemonLog? = nil) {
        self.log = log
    }

    public var hasScreenCaptureAccess: Bool {
        CGPreflightScreenCaptureAccess()
    }

    public func captureActiveWindow(pid: pid_t) -> CGImage? {
        guard pid > 0 else { return nil }
        guard preflight() else { return nil }
        return Self.capture(pid: pid, log: log)
    }

    private func preflight() -> Bool {
        if CGPreflightScreenCaptureAccess() {
            return true
        }
        lock.lock()
        defer { lock.unlock() }
        if !deniedLogged {
            deniedLogged = true
            log?.warn(
                "screen recording permission not granted; visual capture is disabled "
                    + "(grant Screen Recording to memex-daemon)"
            )
        }
        return false
    }

    private static func capture(pid: pid_t, log: DaemonLog?) -> CGImage? {
        let box = CaptureResultBox()
        let semaphore = DispatchSemaphore(value: 0)

        Task.detached(priority: .utility) {
            defer { semaphore.signal() }
            do {
                let content = try await SCShareableContent.excludingDesktopWindows(
                    false,
                    onScreenWindowsOnly: true
                )
                guard let window = pickWindow(in: content, pid: pid) else {
                    return
                }
                let filter = SCContentFilter(desktopIndependentWindow: window)
                let configuration = SCStreamConfiguration()
                let scale = max(1.0, CGFloat(filter.pointPixelScale))
                configuration.width = Int(max(1, window.frame.width * scale))
                configuration.height = Int(max(1, window.frame.height * scale))
                configuration.showsCursor = false

                let image = try await SCScreenshotManager.captureImage(
                    contentFilter: filter,
                    configuration: configuration
                )
                box.set(image)
            } catch {
                log?.debug("screen capture failed for pid \(pid): \(error)")
            }
        }

        _ = semaphore.wait(timeout: .now() + 8)
        return box.get()
    }

    private static func pickWindow(in content: SCShareableContent, pid: pid_t) -> SCWindow? {
        content.windows
            .filter { window in
                guard window.isOnScreen,
                      let application = window.owningApplication,
                      application.processID == pid,
                      window.frame.width > 1,
                      window.frame.height > 1
                else {
                    return false
                }
                return true
            }
            .max { lhs, rhs in
                lhs.frame.width * lhs.frame.height
                    < rhs.frame.width * rhs.frame.height
            }
    }
}

/// Thread-safe slot for the async capture result.
private final class CaptureResultBox: @unchecked Sendable {
    private let lock = NSLock()
    private var image: CGImage?

    func set(_ image: CGImage?) {
        lock.lock()
        self.image = image
        lock.unlock()
    }

    func get() -> CGImage? {
        lock.lock()
        defer { lock.unlock() }
        return image
    }
}