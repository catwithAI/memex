import Foundation
import Testing

@testable import MemexDaemonCore

@Suite struct HTTPFramingTests {
    private func parse(_ raw: String) throws -> HTTPRequestParser.ParseResult {
        try HTTPRequestParser.parse(Data(raw.utf8))
    }

    private func complete(_ raw: String) throws -> HTTPRequest {
        switch try parse(raw) {
        case .complete(let request, _):
            return request
        case .incomplete:
            Issue.record("expected a complete request")
            throw TestSupport.TestError.unexpectedResponse("incomplete")
        }
    }

    @Test func parsesSimpleGETRequest() throws {
        let raw = "GET /health?verbose=1 HTTP/1.1\r\nHost: 127.0.0.1\r\nUser-Agent: MemexTest\r\n\r\n"
        let request = try complete(raw)

        #expect(request.method == "GET")
        #expect(request.path == "/health?verbose=1")
        #expect(request.routePath == "/health")
        #expect(request.version == "HTTP/1.1")
        #expect(request.header("host") == "127.0.0.1")
        #expect(request.header("USER-AGENT") == "MemexTest")
        #expect(request.body.isEmpty)
    }

    @Test func acceptsLFOnlyHeaderTerminator() throws {
        let request = try complete("GET /health HTTP/1.1\nHost: x\n\n")
        #expect(request.routePath == "/health")
    }

    @Test func incompleteHeadersThenCompleteAfterMoreData() throws {
        let partial = Data("GET /health HTTP/1.1\r\nHost: 127".utf8)
        #expect(try HTTPRequestParser.parse(partial) == .incomplete)

        var full = partial
        full.append(Data(".0.0.1\r\n\r\n".utf8))
        let request = try complete(String(decoding: full, as: UTF8.self))
        #expect(request.header("host") == "127.0.0.1")
    }

    @Test func partialBodyIsIncomplete() throws {
        let body = #"{"source":"terminal","event_type":"cmd_exec"}"#
        let header = "POST /v1/events HTTP/1.1\r\nContent-Type: application/json\r\nContent-Length: \(body.utf8.count)\r\n\r\n"
        let half = String(body.prefix(5))
        var data = Data((header + half).utf8)

        #expect(try HTTPRequestParser.parse(data) == .incomplete)

        data.append(Data(body.dropFirst(5).utf8))
        guard case .complete(let request, let consumed) = try HTTPRequestParser.parse(data) else {
            Issue.record("expected complete after body arrived")
            return
        }
        #expect(String(decoding: request.body, as: UTF8.self) == body)
        #expect(consumed == data.count)
    }

    @Test func consumedBytesAllowPipelining() throws {
        let body = "abc"
        let raw = "POST /v1/events HTTP/1.1\r\nContent-Length: 3\r\n\r\nabcGET /health HTTP/1.1\r\n\r\n"
        guard case .complete(let request, let consumed) = try parse(raw) else {
            Issue.record("expected complete")
            return
        }
        #expect(consumed == raw.utf8.count - "GET /health HTTP/1.1\r\n\r\n".utf8.count)
        #expect(String(decoding: request.body, as: UTF8.self) == body)
    }

    @Test func duplicateHeadersAreJoined() throws {
        let request = try complete("GET / HTTP/1.1\r\nX-Test: one\r\nX-Test: two\r\n\r\n")
        #expect(request.header("x-test") == "one, two")
    }

    @Test func malformedRequestsThrow() {
        #expect {
            try parse("GET /health\r\n\r\n")
        } throws: { (error: any Error) in
            (error as? HTTPParseError) == .malformedRequestLine
        }
        #expect {
            try parse("GET /health HTTP/1.1\r\nNotAHeader\r\n\r\n")
        } throws: { (error: any Error) in
            (error as? HTTPParseError) == .malformedHeader("NotAHeader")
        }
        #expect {
            try parse("POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n")
        } throws: { (error: any Error) in
            (error as? HTTPParseError) == .unsupportedTransferEncoding("chunked")
        }
        #expect {
            try parse("POST / HTTP/1.1\r\nContent-Length: abc\r\n\r\n")
        } throws: { (error: any Error) in
            (error as? HTTPParseError) == .invalidContentLength("abc")
        }
        #expect {
            try parse("POST / HTTP/1.1\r\nContent-Length: 5000000\r\n\r\n")
        } throws: { (error: any Error) in
            (error as? HTTPParseError) == .bodyTooLarge
        }
    }

    @Test func oversizedHeadersThrow() {
        let huge = Data(repeating: 0x41, count: HTTPRequestParser.maxHeaderBytes + 1)
        #expect {
            try HTTPRequestParser.parse(huge)
        } throws: { (error: any Error) in
            (error as? HTTPParseError) == .headersTooLarge
        }
    }

    @Test func emptyBufferIsIncomplete() throws {
        #expect(try HTTPRequestParser.parse(Data()) == .incomplete)
    }

    @Test func responseSerializationAddsLengthAndConnection() {
        let response = HTTPResponse(
            status: 202,
            headers: ["Content-Type": "application/json", "X-Test": "yes"],
            body: Data(#"{"accepted":1}"#.utf8)
        )
        let serialized = String(decoding: response.serialized(), as: UTF8.self)

        #expect(serialized.hasPrefix("HTTP/1.1 202 Accepted\r\n"))
        #expect(serialized.contains("Content-Length: 14\r\n"))
        #expect(serialized.contains("Connection: close\r\n"))
        #expect(serialized.contains("Content-Type: application/json\r\n"))
        #expect(serialized.hasSuffix("\r\n\r\n{\"accepted\":1}"))
    }

    @Test func noContentResponseHasZeroLength() {
        let response = HTTPResponse(status: 204)
        let serialized = String(decoding: response.serialized(), as: UTF8.self)
        #expect(serialized.hasPrefix("HTTP/1.1 204 No Content\r\n"))
        #expect(serialized.contains("Content-Length: 0\r\n"))
    }

    @Test func jsonResponseIsValidAndTyped() throws {
        let response = HTTPResponse.json(status: 200, object: ["status": "ok", "pid": 12])
        #expect(response.headers["Content-Type"] == "application/json; charset=utf-8")
        let object = try TestSupport.jsonBody(of: response)
        #expect(object["status"] as? String == "ok")
        #expect(object["pid"] as? Int == 12)
    }
}