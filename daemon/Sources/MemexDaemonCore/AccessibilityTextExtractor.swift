import ApplicationServices
import Foundation

/// Extracts visible structured text from the focused window of `pid` using the
/// macOS Accessibility tree (Screenpipe-style fast path before falling back to
/// screenshot + Vision OCR).
public protocol AccessibilityTextExtracting: Sendable {
    /// Returns `(windowTitle, lines)` for the focused window of `pid`, or `nil`
    /// when Accessibility permission is unavailable or no useful text was found.
    func extractFocusedWindowText(pid: pid_t) -> (title: String, lines: [String])?
}

/// Closure-backed extractor used by unit tests.
public struct ClosureAccessibilityTextExtractor: AccessibilityTextExtracting {
    private let handler: @Sendable (pid_t) -> (title: String, lines: [String])?

    public init(_ handler: @escaping @Sendable (pid_t) -> (title: String, lines: [String])?) {
        self.handler = handler
    }

    public func extractFocusedWindowText(pid: pid_t) -> (title: String, lines: [String])? {
        handler(pid)
    }
}

/// Production macOS Accessibility tree walker with strict depth/node budgets so
/// it never stalls the capture queue.
public final class AppleAccessibilityTextExtractor: AccessibilityTextExtracting, @unchecked Sendable {
    private let maxNodes: Int
    private let maxDepth: Int
    private let maxChars: Int
    private let log: DaemonLog?
    private let lock = NSLock()
    private var deniedLogged = false

    public init(
        maxNodes: Int = 250,
        maxDepth: Int = 12,
        maxChars: Int = 8_000,
        log: DaemonLog? = nil
    ) {
        self.maxNodes = max(16, maxNodes)
        self.maxDepth = max(2, maxDepth)
        self.maxChars = max(500, maxChars)
        self.log = log
    }

    public func extractFocusedWindowText(pid: pid_t) -> (title: String, lines: [String])? {
        guard pid > 0 else { return nil }
        guard AXIsProcessTrusted() else {
            logDeniedOnce()
            return nil
        }

        let appElement = AXUIElementCreateApplication(pid)
        var focusedRef: CFTypeRef?
        let status = AXUIElementCopyAttributeValue(
            appElement,
            kAXFocusedWindowAttribute as CFString,
            &focusedRef
        )
        guard status == .success, let focusedRef else { return nil }
        let windowElement = unsafeBitCast(focusedRef, to: AXUIElement.self)

        let title = copyStringAttribute(windowElement, kAXTitleAttribute as CFString) ?? ""

        var lines: [String] = []
        var totalChars = 0
        var visited = 0
        var queue: [(AXUIElement, Int)] = [(windowElement, 0)]
        var head = 0

        while head < queue.count, visited < maxNodes, totalChars < maxChars {
            let (node, depth) = queue[head]
            head += 1
            visited += 1

            let role = copyStringAttribute(node, kAXRoleAttribute as CFString) ?? ""
            if role == "AXSecureTextField" {
                continue
            }

            if let text = extractNodeText(node, role: role) {
                for rawLine in text.components(separatedBy: .newlines) {
                    let trimmed = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
                    guard trimmed.count >= 2 else { continue }
                    lines.append(trimmed)
                    totalChars += trimmed.count
                    if totalChars >= maxChars { break }
                }
            }

            guard depth < maxDepth else { continue }
            for child in copyChildren(node) {
                if queue.count >= maxNodes * 2 { break }
                queue.append((child, depth + 1))
            }
        }

        guard !lines.isEmpty else { return nil }
        return (title: title, lines: lines)
    }

    private func extractNodeText(_ element: AXUIElement, role: String) -> String? {
        switch role {
        case "AXStaticText", "AXTextArea", "AXTextField", "AXWebArea":
            if let value = copyStringAttribute(element, kAXValueAttribute as CFString),
               !value.isEmpty {
                return value
            }
            if let title = copyStringAttribute(element, kAXTitleAttribute as CFString),
               !title.isEmpty {
                return title
            }
            return nil
        case "AXHeading", "AXLink", "AXCell":
            return copyStringAttribute(element, kAXTitleAttribute as CFString)
                ?? copyStringAttribute(element, kAXDescriptionAttribute as CFString)
        default:
            return nil
        }
    }

    private func copyStringAttribute(_ element: AXUIElement, _ attribute: CFString) -> String? {
        var value: CFTypeRef?
        let status = AXUIElementCopyAttributeValue(element, attribute, &value)
        guard status == .success, let str = value as? String else { return nil }
        return str
    }

    private func copyChildren(_ element: AXUIElement) -> [AXUIElement] {
        var value: CFTypeRef?
        let status = AXUIElementCopyAttributeValue(
            element,
            kAXChildrenAttribute as CFString,
            &value
        )
        guard status == .success, let array = value as? [AXUIElement] else {
            return []
        }
        return array
    }

    private func logDeniedOnce() {
        lock.lock()
        defer { lock.unlock() }
        guard !deniedLogged else { return }
        deniedLogged = true
        log?.debug(
            "accessibility permission not granted; AX text fast-path disabled, using OCR fallback"
        )
    }
}
