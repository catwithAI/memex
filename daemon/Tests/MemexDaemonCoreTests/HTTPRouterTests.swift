import Foundation
import Testing

@testable import MemexDaemonCore

@Suite struct HTTPRouterTests {
    private func makeRouter(_ buffer: EventBuffer) -> HTTPRouter {
        let clock: @Sendable () -> Date = { Date(timeIntervalSince1970: 1_012) }
        return HTTPRouter(
            buffer: buffer,
            pid: 4242,
            startedAt: Date(timeIntervalSince1970: 1_000),
            now: clock
        )
    }

    private func eventJSON(ts: Int, text: String = "git status") -> String {
        #"{"ts":\#(ts),"source":"terminal","event_type":"cmd_exec","app":"zsh","context_key":"memex","text_content":"\#(text)"}"#
    }

    private func post(_ router: HTTPRouter, _ body: String) -> HTTPResponse {
        router.handle(
            HTTPRequest(
                method: "POST",
                path: "/v1/events",
                headers: ["content-type": "application/json"],
                body: Data(body.utf8)
            )
        )
    }

    @Test func healthReportsStatusPidBufferAndUptime() throws {
        let fixture = try BufferFixture()
        let router = makeRouter(fixture.buffer)
        fixture.buffer.append(RawEvent(ts: 1, source: "system", eventType: "app_focus"))

        let response = router.handle(HTTPRequest(method: "GET", path: "/health?probe=1"))

        #expect(response.status == 200)
        #expect(response.headers["Content-Type"] == "application/json; charset=utf-8")
        #expect(response.headers["Access-Control-Allow-Origin"] == "*")

        let json = try TestSupport.jsonBody(of: response)
        #expect(json["status"] as? String == "ok")
        #expect(json["pid"] as? Int == 4242)
        #expect(json["buffered_events"] as? Int == 1)
        #expect(json["uptime_sec"] as? Int == 12)
    }

    @Test func preflightReturnsNoContentWithCORS() throws {
        let fixture = try BufferFixture()
        let router = makeRouter(fixture.buffer)
        let response = router.handle(HTTPRequest(method: "OPTIONS", path: "/v1/events"))

        #expect(response.status == 204)
        #expect(response.body.isEmpty)
        #expect(response.headers["Access-Control-Allow-Origin"] == "*")
        #expect(response.headers["Access-Control-Allow-Methods"] == "POST, OPTIONS")
        #expect(response.headers["Access-Control-Allow-Headers"] == "Content-Type")
        #expect(response.headers["Content-Length"] == nil)
        #expect(String(decoding: response.serialized(), as: UTF8.self).contains("Content-Length: 0"))
    }

    @Test func postSingleEventIsAcceptedAndBuffered() throws {
        let fixture = try BufferFixture()
        let router = makeRouter(fixture.buffer)

        let response = post(router, eventJSON(ts: 111))

        #expect(response.status == 202)
        #expect(try TestSupport.jsonBody(of: response)["accepted"] as? Int == 1)
        #expect(fixture.buffer.bufferedEventCount == 1)

        fixture.buffer.flushNow()
        let stored = try fixture.store.recentEvents().first
        #expect(stored?.source == "terminal")
        #expect(stored?.eventType == "cmd_exec")
        #expect(stored?.textContent == "git status")
        #expect(stored?.ts == 111)
    }

    @Test func postBatchEvents() throws {
        let fixture = try BufferFixture()
        let router = makeRouter(fixture.buffer)

        let body = #"""
        {"events":[
          \#(eventJSON(ts: 1, text: "one")),
          \#(eventJSON(ts: 2, text: "two"))
        ]}
        """#
        let response = post(router, body)

        #expect(response.status == 202)
        #expect(try TestSupport.jsonBody(of: response)["accepted"] as? Int == 2)
        #expect(fixture.buffer.bufferedEventCount == 2)

        fixture.buffer.flushNow()
        #expect(try fixture.store.eventCount() == 2)
    }

    @Test func postInvalidJSONReturns400() throws {
        let fixture = try BufferFixture()
        let router = makeRouter(fixture.buffer)

        let response = post(router, "{not json")

        #expect(response.status == 400)
        let json = try TestSupport.jsonBody(of: response)
        #expect(json["error"] as? String != nil)
        #expect(fixture.buffer.bufferedCount == 0)
        #expect(response.headers["Access-Control-Allow-Origin"] == "*")
    }

    @Test func postMissingSourceReturns400() throws {
        let fixture = try BufferFixture()
        let router = makeRouter(fixture.buffer)

        let response = post(router, #"{"event_type":"cmd_exec"}"#)
        #expect(response.status == 400)
        let message = try TestSupport.jsonBody(of: response)["error"] as? String
        #expect(message?.contains("source") == true)
    }

    @Test func postEmptyBodyReturns400() throws {
        let fixture = try BufferFixture()
        let router = makeRouter(fixture.buffer)

        #expect(post(router, "").status == 400)
        #expect(post(router, "{}").status == 400)
    }

    @Test func unknownPathReturns404() throws {
        let fixture = try BufferFixture()
        let router = makeRouter(fixture.buffer)

        let response = router.handle(HTTPRequest(method: "GET", path: "/nope"))
        #expect(response.status == 404)
        #expect(try TestSupport.jsonBody(of: response)["error"] != nil)
    }

    @Test func methodNotAllowed() throws {
        let fixture = try BufferFixture()
        let router = makeRouter(fixture.buffer)

        let getIngest = router.handle(HTTPRequest(method: "GET", path: "/v1/events"))
        #expect(getIngest.status == 405)
        #expect(getIngest.headers["Allow"] == "POST, OPTIONS")

        let postHealth = router.handle(HTTPRequest(method: "POST", path: "/health"))
        #expect(postHealth.status == 405)
        #expect(postHealth.headers["Allow"] == "GET, OPTIONS")
    }

    @Test func headHealthReturnsBodyAndStatus() throws {
        let fixture = try BufferFixture()
        let router = makeRouter(fixture.buffer)
        let response = router.handle(HTTPRequest(method: "HEAD", path: "/health"))
        #expect(response.status == 200)
        #expect(!response.body.isEmpty)
    }

    @Test func ingestThenFlushPersistsPayload() throws {
        let fixture = try BufferFixture()
        let router = makeRouter(fixture.buffer)

        let body = #"{"source":"browser","event_type":"page_visit","app":"com.google.Chrome","payload":{"url":"https://example.com","dwell_ms":2000}}"#
        #expect(post(router, body).status == 202)
        fixture.buffer.flushNow()

        let stored = try fixture.store.recentEvents().first
        let payload = try TestSupport.jsonObject(Data((stored?.payloadJSON ?? "{}").utf8))
        #expect(payload["url"] as? String == "https://example.com")
        #expect(payload["dwell_ms"] as? Int == 2000)
    }
}

