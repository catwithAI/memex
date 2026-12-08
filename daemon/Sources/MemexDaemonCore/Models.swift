import Foundation

/// The unified event envelope ingested through the Unix socket / HTTP API and
/// persisted into the `events` table.
public struct RawEvent: Equatable, Sendable {
    /// Unix epoch in milliseconds.
    public var ts: Int64
    /// `system` | `terminal` | `browser` | `feishu` | `clipboard`
    public var source: String
    public var eventType: String
    /// Bundle id or app name.
    public var app: String
    /// Grouping key: domain, git repo, cwd or window/chat title.
    public var contextKey: String
    /// Plain searchable text indexed by FTS5.
    public var textContent: String
    /// Compact JSON object text.
    public var payloadJSON: String

    public init(
        ts: Int64,
        source: String,
        eventType: String,
        app: String = "",
        contextKey: String = "",
        textContent: String = "",
        payloadJSON: String = "{}"
    ) {
        self.ts = ts
        self.source = source
        self.eventType = eventType
        self.app = app
        self.contextKey = contextKey
        self.textContent = textContent
        self.payloadJSON = payloadJSON
    }

    public static func nowMilliseconds() -> Int64 {
        Int64((Date().timeIntervalSince1970 * 1000).rounded())
    }
}

/// A continuous activity span, coalesced in daemon memory and flushed to
/// `activity_spans`.
public struct ActivitySpan: Equatable, Sendable {
    public var startTs: Int64
    public var endTs: Int64
    public var app: String
    public var appName: String
    public var windowTitle: String
    public var contextKey: String
    public var isIdle: Bool
    public var inputEvents: Int

    public init(
        startTs: Int64,
        endTs: Int64,
        app: String,
        appName: String = "",
        windowTitle: String = "",
        contextKey: String = "",
        isIdle: Bool = false,
        inputEvents: Int = 0
    ) {
        self.startTs = startTs
        self.endTs = endTs
        self.app = app
        self.appName = appName
        self.windowTitle = windowTitle
        self.contextKey = contextKey
        self.isIdle = isIdle
        self.inputEvents = inputEvents
    }

    /// `(end_ts - start_ts) / 1000.0`, clamped to zero for clock skew.
    public var durationSec: Double {
        max(0, Double(endTs - startTs) / 1000.0)
    }
}

/// Helpers for turning String-keyed dictionaries into the compact JSON text
/// stored in `payload_json`.
public enum JSONPayload {
    public static func encode(_ object: [String: Any]) -> String {
        guard JSONSerialization.isValidJSONObject(object),
              let data = try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys]),
              let text = String(data: data, encoding: .utf8)
        else {
            return "{}"
        }
        return text
    }
}

extension String {
    /// Truncates the receiver so that its UTF-8 representation is at most
    /// `maxBytes` bytes, never splitting a scalar.
    public func truncatedUTF8(maxBytes: Int) -> (text: String, truncated: Bool) {
        guard maxBytes >= 0 else { return ("", true) }
        guard utf8.count > maxBytes else { return (self, false) }

        var result = String()
        var used = 0
        result.reserveCapacity(maxBytes)
        for scalar in unicodeScalars {
            let width = String(scalar).utf8.count
            if used + width > maxBytes { break }
            result.unicodeScalars.append(scalar)
            used += width
        }
        return (result, true)
    }
}