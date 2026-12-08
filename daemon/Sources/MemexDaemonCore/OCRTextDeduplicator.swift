import Foundation

/// Incrementally deduplicates OCR text per `(app, windowTitle)`.
///
/// OCR runs against full window screenshots, so a one-message scroll would
/// otherwise re-emit the whole conversation. Each window keeps a sliding
/// window of recently observed normalized lines; only lines whose occurrence
/// count exceeds the historical count are emitted.
public final class OCRTextDeduplicator: @unchecked Sendable {
    private struct WindowKey: Hashable {
        let app: String
        let windowTitle: String
    }

    private let lock = NSLock()
    private let windowSize: Int
    private let maxWindows: Int
    private var histories: [WindowKey: [String]] = [:]

    public init(windowSize: Int = 240, maxWindows: Int = 64) {
        self.windowSize = max(1, windowSize)
        self.maxWindows = max(1, maxWindows)
    }

    /// Returns only the newly appeared normalized lines, in screen order.
    public func newLines(app: String, windowTitle: String, rawText: String) -> [String] {
        newLines(app: app, windowTitle: windowTitle, lines: rawText.components(separatedBy: .newlines))
    }

    /// Returns only the newly appeared normalized lines, in screen order.
    public func newLines(app: String, windowTitle: String, lines: [String]) -> [String] {
        let normalized = Self.normalize(lines)
        guard !normalized.isEmpty else { return [] }

        lock.lock()
        defer { lock.unlock() }

        let key = WindowKey(app: app, windowTitle: windowTitle)
        let history = histories[key] ?? []

        var remaining: [String: Int] = [:]
        for line in history {
            remaining[line, default: 0] += 1
        }

        var emitted: [String] = []
        for line in normalized {
            if let count = remaining[line], count > 0 {
                remaining[line] = count - 1
            } else {
                emitted.append(line)
            }
        }

        var updated = history
        updated.append(contentsOf: normalized)
        if updated.count > windowSize {
            updated.removeFirst(updated.count - windowSize)
        }
        histories[key] = updated

        if histories.count > maxWindows {
            evictOldestWindow(excluding: key)
        }

        return emitted
    }

    public func reset(app: String, windowTitle: String) {
        lock.lock()
        histories[WindowKey(app: app, windowTitle: windowTitle)] = nil
        lock.unlock()
    }

    public func resetAll() {
        lock.lock()
        histories.removeAll()
        lock.unlock()
    }

    /// Drops the most recently inserted window when the cache grows too large.
    private func evictOldestWindow(excluding key: WindowKey) {
        if let victim = histories.keys.first(where: { $0 != key }) {
            histories[victim] = nil
        }
    }

    // MARK: - Normalization

    private static func normalize(_ lines: [String]) -> [String] {
        var result: [String] = []
        result.reserveCapacity(lines.count)
        for line in lines {
            let collapsed = line
                .split(whereSeparator: { $0.isWhitespace })
                .joined(separator: " ")
            guard !collapsed.isEmpty else { continue }
            guard containsMeaningfulCharacters(collapsed) else { continue }
            result.append(collapsed)
        }
        return result
    }

    /// Drops punctuation-only OCR noise such as `—`, `|`, `...`.
    private static func containsMeaningfulCharacters(_ line: String) -> Bool {
        line.unicodeScalars.contains { scalar in
            CharacterSet.alphanumerics.contains(scalar)
        }
    }
}