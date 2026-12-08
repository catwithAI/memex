import Foundation

public enum EventParseError: Error, Equatable, CustomStringConvertible {
    case emptyInput
    case invalidJSON(String)
    case notAnObject
    case missingField(String)
    case invalidField(String, String)
    case invalidPayload(String)

    public var description: String {
        switch self {
        case .emptyInput:
            return "empty payload"
        case .invalidJSON(let detail):
            return "invalid JSON: \(detail)"
        case .notAnObject:
            return "top-level JSON value must be an object"
        case .missingField(let field):
            return "missing required field '\(field)'"
        case .invalidField(let field, let detail):
            return "invalid field '\(field)': \(detail)"
        case .invalidPayload(let detail):
            return "invalid payload: \(detail)"
        }
    }
}

/// Parses the shared ingestion envelope (single object, `{"events": [...]}`,
/// or NDJSON lines) into `RawEvent` values.
public struct EventParser: Sendable {
    public typealias Clock = @Sendable () -> Int64

    private let now: Clock

    public init(now: @escaping Clock = { RawEvent.nowMilliseconds() }) {
        self.now = now
    }

    /// Parses a single JSON event object.
    public func parseEvent(from data: Data) throws -> RawEvent {
        guard !data.isEmpty else { throw EventParseError.emptyInput }
        let object: Any
        do {
            object = try JSONSerialization.jsonObject(with: data, options: [.fragmentsAllowed])
        } catch {
            throw EventParseError.invalidJSON(error.localizedDescription)
        }
        return try parseEventObject(object)
    }

    /// Parses the HTTP ingestion body: either a single event object or
    /// `{"events": [ ... ]}`. A bare JSON array is accepted as a convenience.
    public func parseIngestPayload(_ data: Data) throws -> [RawEvent] {
        guard !data.isEmpty else { throw EventParseError.emptyInput }
        let object: Any
        do {
            object = try JSONSerialization.jsonObject(with: data, options: [.fragmentsAllowed])
        } catch {
            throw EventParseError.invalidJSON(error.localizedDescription)
        }

        if let dictionary = object as? [String: Any] {
            if let rawEvents = dictionary["events"] {
                guard let array = rawEvents as? [Any] else {
                    throw EventParseError.invalidField("events", "expected an array")
                }
                return try array.map { try parseEventObject($0) }
            }
            return [try parseEventObject(dictionary)]
        }
        if let array = object as? [Any] {
            return try array.map { try parseEventObject($0) }
        }
        throw EventParseError.notAnObject
    }

    /// Parses a single NDJSON line.
    public func parseLine<S: DataProtocol>(_ line: S) throws -> RawEvent {
        let data = Data(line)
        guard !data.isEmpty else { throw EventParseError.emptyInput }
        return try parseEvent(from: data)
    }

    /// Parses NDJSON content, ignoring blank lines and tolerating CRLF.
    public func parseLines(_ data: Data) throws -> [RawEvent] {
        parseLinesSkippingInvalid(data).events
    }

    /// Parses NDJSON content and reports per-line failures instead of aborting
    /// the whole batch (used by the socket server so one bad write cannot wedge
    /// a client).
    public func parseLinesSkippingInvalid(_ data: Data) -> (events: [RawEvent], errors: [EventParseError]) {
        var events: [RawEvent] = []
        var errors: [EventParseError] = []
        for line in Self.splitLines(data) {
            do {
                events.append(try parseLine(line))
            } catch let error as EventParseError {
                errors.append(error)
            } catch {
                errors.append(.invalidJSON(error.localizedDescription))
            }
        }
        return (events, errors)
    }

    /// Splits NDJSON bytes into lines without trailing line terminators.
    public static func splitLines(_ data: Data) -> [Data] {
        var lines: [Data] = []
        var start = data.startIndex
        var index = data.startIndex
        while index < data.endIndex {
            if data[index] == 0x0A {
                lines.append(normalizeLine(data[start..<index]))
                start = data.index(after: index)
            }
            index = data.index(after: index)
        }
        if start < data.endIndex {
            lines.append(normalizeLine(data[start..<data.endIndex]))
        }
        return lines.filter { !$0.isEmpty }
    }

    private static func normalizeLine(_ slice: Data.SubSequence) -> Data {
        var line = Data(slice)
        while line.last == 0x0D || line.last == 0x20 || line.last == 0x09 {
            line.removeLast()
        }
        while line.first == 0x20 || line.first == 0x09 {
            line.removeFirst()
        }
        return line
    }

    // MARK: - Field extraction

    private func parseEventObject(_ object: Any) throws -> RawEvent {
        guard let dictionary = object as? [String: Any] else {
            throw EventParseError.notAnObject
        }

        let source = try requiredString(dictionary, "source")
        let eventType = try requiredString(dictionary, "event_type")

        let ts: Int64
        if let rawTs = dictionary["ts"], !(rawTs is NSNull) {
            guard let number = rawTs as? NSNumber else {
                throw EventParseError.invalidField("ts", "expected an integer Unix timestamp in milliseconds")
            }
            let doubleValue = number.doubleValue
            guard doubleValue.isFinite, doubleValue >= 0,
                  doubleValue < Double(Int64.max / 2) else {
                throw EventParseError.invalidField("ts", "timestamp is out of range")
            }
            ts = Int64(doubleValue.rounded())
        } else {
            ts = now()
        }

        let app = try optionalString(dictionary, "app")
        let contextKey = try optionalString(dictionary, "context_key")
        let textContent = try optionalString(dictionary, "text_content")

        let payloadJSON: String
        if let rawPayload = dictionary["payload"], !(rawPayload is NSNull) {
            guard let payload = rawPayload as? [String: Any] else {
                throw EventParseError.invalidPayload("expected a JSON object")
            }
            guard JSONSerialization.isValidJSONObject(payload) else {
                throw EventParseError.invalidPayload("payload is not serializable")
            }
            do {
                let data = try JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys])
                payloadJSON = String(data: data, encoding: .utf8) ?? "{}"
            } catch {
                throw EventParseError.invalidPayload(error.localizedDescription)
            }
        } else {
            payloadJSON = "{}"
        }

        return RawEvent(
            ts: ts,
            source: source,
            eventType: eventType,
            app: app,
            contextKey: contextKey,
            textContent: textContent,
            payloadJSON: payloadJSON
        )
    }

    private func requiredString(_ dictionary: [String: Any], _ key: String) throws -> String {
        guard let value = dictionary[key], !(value is NSNull) else {
            throw EventParseError.missingField(key)
        }
        guard let string = value as? String else {
            throw EventParseError.invalidField(key, "expected a string")
        }
        let trimmed = string.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            throw EventParseError.missingField(key)
        }
        return trimmed
    }

    private func optionalString(_ dictionary: [String: Any], _ key: String) throws -> String {
        guard let value = dictionary[key], !(value is NSNull) else { return "" }
        guard let string = value as? String else {
            throw EventParseError.invalidField(key, "expected a string")
        }
        return string
    }
}