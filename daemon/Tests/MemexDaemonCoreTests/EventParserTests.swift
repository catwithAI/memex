import Foundation
import Testing

@testable import MemexDaemonCore

private let fixedTimestamp: Int64 = 1_733_627_700_000

@Suite struct EventParserTests {
    private func parser() -> EventParser {
        let now = fixedTimestamp
        return EventParser(now: { now })
    }

    private func expectParseError(
        _ data: Data,
        matching predicate: (EventParseError) -> Bool
    ) {
        do {
            _ = try parser().parseEvent(from: data)
            Issue.record("expected a parse error, but parsing succeeded")
        } catch let error as EventParseError {
            #expect(predicate(error), "unexpected parse error: \(error)")
        } catch {
            Issue.record("unexpected error type: \(error)")
        }
    }

    @Test func parsesFullEventAndDefaultsOptionalFields() throws {
        let json = #"""
        {
          "ts": 1733627700123,
          "source": "terminal",
          "event_type": "cmd_exec",
          "app": "zsh",
          "context_key": "memex",
          "text_content": "git status\n/Users/thoma/self_codes/memex",
          "payload": {
            "command": "git status",
            "cwd": "/Users/thoma/self_codes/memex",
            "exit_code": 0,
            "duration_ms": 42
          }
        }
        """#
        let event = try parser().parseEvent(from: Data(json.utf8))

        #expect(event.ts == 1_733_627_700_123)
        #expect(event.source == "terminal")
        #expect(event.eventType == "cmd_exec")
        #expect(event.app == "zsh")
        #expect(event.contextKey == "memex")
        #expect(event.textContent == "git status\n/Users/thoma/self_codes/memex")

        let payload = try TestSupport.jsonObject(Data(event.payloadJSON.utf8))
        #expect(payload["command"] as? String == "git status")
        #expect(payload["exit_code"] as? Int == 0)
        #expect(payload["duration_ms"] as? Int == 42)
    }

    @Test func defaultsTimestampAndOptionalFields() throws {
        let json = #"{"source":"system","event_type":"app_focus"}"#
        let event = try parser().parseEvent(from: Data(json.utf8))

        #expect(event.ts == fixedTimestamp)
        #expect(event.app == "")
        #expect(event.contextKey == "")
        #expect(event.textContent == "")
        #expect(event.payloadJSON == "{}")
    }

    @Test func nullPayloadBecomesEmptyObject() throws {
        let json = #"{"ts":5,"source":"system","event_type":"app_focus","payload":null}"#
        let event = try parser().parseEvent(from: Data(json.utf8))
        #expect(event.payloadJSON == "{}")
        #expect(event.ts == 5)
    }

    @Test func payloadIsCanonicalizedSortedJSON() throws {
        let json = #"{"source":"terminal","event_type":"cmd_exec","payload":{"z":1,"a":{"nested":true},"list":[1,2,3]}}"#
        let event = try parser().parseEvent(from: Data(json.utf8))
        #expect(event.payloadJSON == #"{"a":{"nested":true},"list":[1,2,3],"z":1}"#)
    }

    @Test func missingRequiredFieldsThrow() throws {
        expectParseError(Data(#"{"event_type":"cmd_exec"}"#.utf8)) {
            $0 == .missingField("source")
        }
        expectParseError(Data(#"{"source":"terminal"}"#.utf8)) {
            $0 == .missingField("event_type")
        }
        expectParseError(Data(#"{"source":"   ","event_type":"x"}"#.utf8)) {
            $0 == .missingField("source")
        }
    }

    @Test func invalidPayloadTypesThrow() throws {
        expectParseError(Data(#"{"source":"system","event_type":"x","payload":[]}"#.utf8)) {
            if case .invalidPayload = $0 { return true }
            return false
        }
        expectParseError(Data(#"{"source":"system","event_type":"x","payload":"text"}"#.utf8)) {
            if case .invalidPayload = $0 { return true }
            return false
        }
    }

    @Test func invalidTypesThrow() throws {
        expectParseError(Data(#"{"source":42,"event_type":"x"}"#.utf8)) {
            $0 == .invalidField("source", "expected a string")
        }
        expectParseError(Data(#"{"source":"system","event_type":"x","app":1}"#.utf8)) {
            if case .invalidField("app", _) = $0 { return true }
            return false
        }
        expectParseError(Data(#"{"source":"system","event_type":"x","ts":"now"}"#.utf8)) {
            if case .invalidField("ts", _) = $0 { return true }
            return false
        }
        expectParseError(Data(#"{"source":"system","event_type":"x","ts":-5}"#.utf8)) {
            if case .invalidField("ts", _) = $0 { return true }
            return false
        }
    }

    @Test func invalidJSONThrows() throws {
        expectParseError(Data(#"{"source":"#.utf8)) {
            if case .invalidJSON = $0 { return true }
            return false
        }
        expectParseError(Data()) { $0 == .emptyInput }
        expectParseError(Data(#"[]"#.utf8)) { $0 == .notAnObject }
    }

    @Test func batchIngestPayload() throws {
        let json = #"""
        {"events":[
          {"ts":1,"source":"terminal","event_type":"cmd_exec","text_content":"one"},
          {"ts":2,"source":"browser","event_type":"page_visit","text_content":"two"},
          {"ts":3,"source":"clipboard","event_type":"clipboard_copy","text_content":"three"}
        ]}
        """#
        let events = try parser().parseIngestPayload(Data(json.utf8))
        #expect(events.count == 3)
        #expect(events.map(\.ts) == [1, 2, 3])
        #expect(events.map(\.source) == ["terminal", "browser", "clipboard"])
    }

    @Test func batchWithOneInvalidEventThrows() throws {
        let json = #"""
        {"events":[
          {"ts":1,"source":"terminal","event_type":"cmd_exec"},
          {"ts":2,"source":"browser"}
        ]}
        """#
        #expect {
            try parser().parseIngestPayload(Data(json.utf8))
        } throws: { error in
            (error as? EventParseError) == .missingField("event_type")
        }
    }

    @Test func eventsKeyMustBeArray() throws {
        let json = #"{"events":{"source":"terminal","event_type":"cmd_exec"}}"#
        #expect {
            try parser().parseIngestPayload(Data(json.utf8))
        } throws: { error in
            (error as? EventParseError) == .invalidField("events", "expected an array")
        }
    }

    @Test func singleObjectAndBareArray() throws {
        let single = try parser().parseIngestPayload(Data(#"{"source":"terminal","event_type":"cmd_exec"}"#.utf8))
        #expect(single.count == 1)

        let array = try parser().parseIngestPayload(
            Data(#"[{"source":"a","event_type":"x"},{"source":"b","event_type":"y"}]"#.utf8)
        )
        #expect(array.count == 2)
        #expect(array.map(\.source) == ["a", "b"])
    }

    @Test func ndjsonLines() throws {
        let ndjson = #"""
        {"ts":1,"source":"terminal","event_type":"cmd_exec","text_content":"ls"}

        {"ts":2,"source":"terminal","event_type":"cmd_exec","text_content":"pwd"}
        """# + "\r\n"
        let events = try parser().parseLines(Data(ndjson.utf8))
        #expect(events.count == 2)
        #expect(events.map(\.textContent) == ["ls", "pwd"])
        #expect(events.map(\.ts) == [1, 2])
    }

    @Test func lineSplittingToleratesWhitespaceAndCRLF() {
        let payload = "  {\"a\":1}  \r\n\r\n{\"b\":2}\r\n"
        let lines = EventParser.splitLines(Data(payload.utf8))
        #expect(lines.count == 2)
        #expect(String(decoding: lines[0], as: UTF8.self) == #"{"a":1}"#)
        #expect(String(decoding: lines[1], as: UTF8.self) == #"{"b":2}"#)
    }

    @Test func skippingInvalidLinesKeepsValidOnes() throws {
        let ndjson = """
        {"source":"terminal","event_type":"cmd_exec"}
        not json
        {"event_type":"missing_source"}
        {"source":"browser","event_type":"page_visit"}
        """
        let result = parser().parseLinesSkippingInvalid(Data(ndjson.utf8))
        #expect(result.events.count == 2)
        #expect(result.events.map(\.source) == ["terminal", "browser"])
        #expect(result.errors.count == 2)
    }
}