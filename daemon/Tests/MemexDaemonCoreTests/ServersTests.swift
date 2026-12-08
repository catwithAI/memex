import Foundation
import Testing

@testable import MemexDaemonCore

@Suite struct ServersTests {
    // MARK: - Unix socket

    @Test func unixSocketIngestsNDJSONLines() throws {
        let fixture = try BufferFixture()
        let server = UnixSocketServer(path: fixture.socketPath, buffer: fixture.buffer)
        try server.start()
        defer { server.stop() }

        let payload = """
        {"ts":1,"source":"terminal","event_type":"cmd_exec","text_content":"git status"}
        {"ts":2,"source":"terminal","event_type":"cmd_exec","text_content":"swift test"}

        """
        try RawUnixSocketClient.send(path: fixture.socketPath, payload: payload)

        #expect(TestSupport.waitUntil { fixture.buffer.bufferedEventCount == 2 })
        fixture.buffer.flushNow()

        let stored = try fixture.store.recentEvents(limit: 10)
        #expect(stored.count == 2)
        #expect(Set(stored.map(\.textContent)) == ["git status", "swift test"])
    }

    @Test func unixSocketSkipsInvalidLines() throws {
        let fixture = try BufferFixture()
        let errors = TestBox<Int>(0)
        let server = UnixSocketServer(
            path: fixture.socketPath,
            buffer: fixture.buffer,
            onError: { _ in errors.value += 1 }
        )
        try server.start()
        defer { server.stop() }

        let payload = """
        definitely-not-json
        {"source":"terminal","event_type":"cmd_exec","text_content":"valid"}
        {"event_type":"missing-source"}

        """
        try RawUnixSocketClient.send(path: fixture.socketPath, payload: payload)

        #expect(TestSupport.waitUntil { fixture.buffer.bufferedEventCount == 1 })
        #expect(TestSupport.waitUntil { errors.value == 2 })
        #expect(fixture.buffer.bufferedEventCount == 1)
    }

    @Test func unixSocketRemovesStaleSocketFile() throws {
        let fixture = try BufferFixture()
        // Simulate a stale socket / junk file left behind by a crash.
        try Data("stale".utf8).write(to: URL(fileURLWithPath: fixture.socketPath))

        let server = UnixSocketServer(path: fixture.socketPath, buffer: fixture.buffer)
        try server.start()
        defer { server.stop() }

        #expect(FileManager.default.fileExists(atPath: fixture.socketPath))
        try RawUnixSocketClient.send(
            path: fixture.socketPath,
            payload: #"{"source":"terminal","event_type":"cmd_exec"}"# + "\n"
        )
        #expect(TestSupport.waitUntil { fixture.buffer.bufferedEventCount == 1 })
    }

    @Test func stopRemovesSocketFile() throws {
        let fixture = try BufferFixture()
        let server = UnixSocketServer(path: fixture.socketPath, buffer: fixture.buffer)
        try server.start()
        #expect(FileManager.default.fileExists(atPath: fixture.socketPath))
        server.stop()
        #expect(!FileManager.default.fileExists(atPath: fixture.socketPath))
        // Stop is idempotent.
        server.stop()
    }

    // MARK: - HTTP

    private func makeRouter(_ buffer: EventBuffer) -> HTTPRouter {
        HTTPRouter(buffer: buffer, pid: 5150, startedAt: Date(timeIntervalSince1970: 0))
    }

    @Test func httpHealthEndpoint() throws {
        let fixture = try BufferFixture()
        let server = HTTPServer(port: 0, router: makeRouter(fixture.buffer))
        try server.start()
        defer { server.stop() }

        let port = try #require(server.boundPort)
        #expect(port > 0)

        let response = try RawHTTPClient.request(port: port, method: "GET", path: "/health")
        #expect(RawHTTPClient.statusCode(of: response) == 200)

        let body = try TestSupport.jsonObject(Data(RawHTTPClient.body(of: response).utf8))
        #expect(body["status"] as? String == "ok")
        #expect(body["pid"] as? Int == 5150)
        #expect(body["buffered_events"] != nil)
        #expect(body["uptime_sec"] != nil)
    }

    @Test func httpIngestionAndPreflight() throws {
        let fixture = try BufferFixture()
        let server = HTTPServer(port: 0, router: makeRouter(fixture.buffer))
        try server.start()
        defer { server.stop() }
        let port = try #require(server.boundPort)

        let preflight = try RawHTTPClient.request(port: port, method: "OPTIONS", path: "/v1/events")
        #expect(RawHTTPClient.statusCode(of: preflight) == 204)
        #expect(preflight.contains("Access-Control-Allow-Origin: *"))

        let body = #"{"ts":42,"source":"browser","event_type":"page_visit","text_content":"example"}"#
        let post = try RawHTTPClient.request(
            port: port,
            method: "POST",
            path: "/v1/events",
            headers: ["Content-Type": "application/json"],
            body: body
        )
        #expect(RawHTTPClient.statusCode(of: post) == 202)

        let responseBody = try TestSupport.jsonObject(Data(RawHTTPClient.body(of: post).utf8))
        #expect(responseBody["accepted"] as? Int == 1)

        #expect(TestSupport.waitUntil { fixture.buffer.bufferedEventCount == 1 })
        fixture.buffer.flushNow()
        #expect(try fixture.store.recentEvents().first?.textContent == "example")
    }

    @Test func httpKeepsServingAfterBadRequests() throws {
        let fixture = try BufferFixture()
        let server = HTTPServer(port: 0, router: makeRouter(fixture.buffer))
        try server.start()
        defer { server.stop() }
        let port = try #require(server.boundPort)

        let bad = try RawHTTPClient.request(port: port, method: "POST", path: "/v1/events", body: "nonsense")
        #expect(RawHTTPClient.statusCode(of: bad) == 400)

        let good = try RawHTTPClient.request(port: port, method: "GET", path: "/health")
        #expect(RawHTTPClient.statusCode(of: good) == 200)
    }

    // MARK: - Daemon wiring

    @Test func daemonStartsServersIngestsAndFlushesOnStop() throws {
        let directory = try TestSupport.makeTempDataDirectory()
        defer { TestSupport.remove(directory) }

        let config = Configuration(
            dataDirectory: directory,
            httpPort: 0,
            flushInterval: 0.1,
            monitorsEnabled: false
        )
        let daemon = MemexDaemon(configuration: config, log: DaemonLog(fileURL: nil, mirrorToStderr: false))
        try daemon.start()
        defer { daemon.stop() }

        #expect(daemon.httpPort > 0)
        #expect(FileManager.default.fileExists(atPath: config.socketPath))
        #expect(FileManager.default.fileExists(atPath: config.databasePath))

        let health = try RawHTTPClient.request(port: daemon.httpPort, method: "GET", path: "/health")
        #expect(RawHTTPClient.statusCode(of: health) == 200)

        // HTTP ingestion.
        let httpBody = #"{"ts":100,"source":"browser","event_type":"page_visit","text_content":"from http"}"#
        let post = try RawHTTPClient.request(
            port: daemon.httpPort,
            method: "POST",
            path: "/v1/events",
            headers: ["Content-Type": "application/json"],
            body: httpBody
        )
        #expect(RawHTTPClient.statusCode(of: post) == 202)

        // Unix socket ingestion.
        try RawUnixSocketClient.send(
            path: config.socketPath,
            payload: #"{"ts":101,"source":"terminal","event_type":"cmd_exec","text_content":"from socket"}"# + "\n"
        )

        #expect(
            TestSupport.waitUntil {
                TestSupport.readEventCount(at: config.databasePath) == 2
            }
        )

        daemon.stop()
        #expect(!FileManager.default.fileExists(atPath: config.socketPath))

        // Reopening the database proves everything was flushed on shutdown.
        let reopened = try SQLiteStore(path: config.databasePath)
        defer { reopened.close() }
        #expect(try reopened.eventCount() == 2)
        let texts = Set(try reopened.recentEvents(limit: 10).map(\.textContent))
        #expect(texts == ["from http", "from socket"])

        // Stopping twice must be safe.
        daemon.stop()
    }

    @Test func daemonRejectsStartAfterStop() throws {
        let directory = try TestSupport.makeTempDataDirectory()
        defer { TestSupport.remove(directory) }

        let config = Configuration(dataDirectory: directory, httpPort: 0, monitorsEnabled: false)
        let daemon = MemexDaemon(configuration: config, log: DaemonLog(fileURL: nil, mirrorToStderr: false))
        daemon.stop()
        #expect(throws: DaemonError.self) {
            try daemon.start()
        }
    }
}