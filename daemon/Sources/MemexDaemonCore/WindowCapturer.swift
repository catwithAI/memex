import CoreGraphics
import Dispatch
import Foundation
import ScreenCaptureKit

/// Captured screenshot plus window identity metadata for multi-screen/multi-window dedup.
public struct CapturedWindow: @unchecked Sendable {
    public let image: CGImage
    public let windowID: CGWindowID
    public let title: String

    public init(image: CGImage, windowID: CGWindowID = 0, title: String = "") {
        self.image = image
        self.windowID = windowID
        self.title = title
    }
}

/// Captures the active window of a target application.
public protocol WindowCapturing: Sendable {
    /// Returns the active on-screen window owned by `pid`, or nil when the
    /// app/window is gone, permissions are missing, or capture failed.
    func captureActiveWindow(pid: pid_t) -> CGImage?

    /// Returns the active window image together with its `windowID` and live
    /// title (useful for distinguishing multiple windows/tabs across screens).
    func captureActiveWindowDetails(pid: pid_t) -> CapturedWindow?
}

public extension WindowCapturing {
    func captureActiveWindowDetails(pid: pid_t) -> CapturedWindow? {
        guard let image = captureActiveWindow(pid: pid) else { return nil }
        return CapturedWindow(image: image)
    }
}

/// Downscales `image` so its width does not exceed `maxWidth`, preserving aspect ratio.
public func downscaleImage(_ image: CGImage, maxWidth: Int) -> CGImage {
    guard maxWidth > 0, image.width > maxWidth, image.height > 0 else {
        return image
    }
    let scale = Double(maxWidth) / Double(image.width)
    let targetW = max(1, maxWidth)
    let targetH = max(1, Int((Double(image.height) * scale).rounded()))
    let colorSpace = CGColorSpaceCreateDeviceRGB()
    guard let context = CGContext(
        data: nil,
        width: targetW,
        height: targetH,
        bitsPerComponent: 8,
        bytesPerRow: 0,
        space: colorSpace,
        bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
    ) else {
        return image
    }
    context.interpolationQuality = .medium
    context.draw(image, in: CGRect(x: 0, y: 0, width: targetW, height: targetH))
    return context.makeImage() ?? image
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
        captureActiveWindowDetails(pid: pid)?.image
    }

    public func captureActiveWindowDetails(pid: pid_t) -> CapturedWindow? {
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

    private static func capture(pid: pid_t, log: DaemonLog?) -> CapturedWindow? {
        let box = CaptureResultBox()
        let semaphore = DispatchSemaphore(value: 0)
        let frontmostIDs = orderedWindowIDs(for: pid)

        Task.detached(priority: .utility) {
            defer { semaphore.signal() }
            do {
                let content = try await SCShareableContent.excludingDesktopWindows(
                    false,
                    onScreenWindowsOnly: true
                )
                guard let window = pickWindow(
                    in: content,
                    pid: pid,
                    orderedWindowIDs: frontmostIDs
                ) else {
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
                box.set(
                    CapturedWindow(
                        image: image,
                        windowID: window.windowID,
                        title: window.title ?? ""
                    )
                )
            } catch {
                log?.debug("screen capture failed for pid \(pid): \(error)")
            }
        }

        _ = semaphore.wait(timeout: .now() + 8)
        return box.get()
    }

    /// Returns normal-layer on-screen window IDs for `pid` in front-to-back z-order.
    /// This accurately identifies the focused window across multiple monitors/windows.
    private static func orderedWindowIDs(for pid: pid_t) -> [CGWindowID] {
        guard let list = CGWindowListCopyWindowInfo(
            [.optionOnScreenOnly, .excludeDesktopElements],
            kCGNullWindowID
        ) as? [[String: Any]] else {
            return []
        }
        var ids: [CGWindowID] = []
        for entry in list {
            guard let ownerPID = entry[kCGWindowOwnerPID as String] as? Int32,
                  ownerPID == pid,
                  let layer = entry[kCGWindowLayer as String] as? Int,
                  layer == 0,
                  let number = entry[kCGWindowNumber as String] as? UInt32
            else {
                continue
            }
            ids.append(CGWindowID(number))
        }
        return ids
    }

    private static func pickWindow(
        in content: SCShareableContent,
        pid: pid_t,
        orderedWindowIDs: [CGWindowID]
    ) -> SCWindow? {
        let candidates = content.windows.filter { window in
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
        guard !candidates.isEmpty else { return nil }

        // Prefer the topmost normal-layer window in z-order (works across displays).
        if !orderedWindowIDs.isEmpty {
            let byID = Dictionary(uniqueKeysWithValues: candidates.map { ($0.windowID, $0) })
            for windowID in orderedWindowIDs {
                if let match = byID[windowID] {
                    return match
                }
            }
        }

        return candidates.max { lhs, rhs in
            lhs.frame.width * lhs.frame.height
                < rhs.frame.width * rhs.frame.height
        }
    }
}

/// Thread-safe slot for the async capture result.
private final class CaptureResultBox: @unchecked Sendable {
    private let lock = NSLock()
    private var result: CapturedWindow?

    func set(_ value: CapturedWindow?) {
        lock.lock()
        self.result = value
        lock.unlock()
    }

    func get() -> CapturedWindow? {
        lock.lock()
        defer { lock.unlock() }
        return result
    }
}