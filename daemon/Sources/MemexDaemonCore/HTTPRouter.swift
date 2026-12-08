import Foundation

/// Routes HTTP requests to the health check and event ingestion endpoints.
public final class HTTPRouter: @unchecked Sendable {
    public typealias Clock = @Sendable () -> Date

    private let buffer: EventBuffer
    private let parser: EventParser
    private let pid: Int32
    private let startedAt: Date
    private let now: Clock

    public init(
        buffer: EventBuffer,
        parser: EventParser = EventParser(),
        pid: Int32 = getpid(),
        startedAt: Date = Date(),
        now: @escaping Clock = { Date() }
    ) {
        self.buffer = buffer
        self.parser = parser
        self.pid = pid
        self.startedAt = startedAt
        self.now = now
    }

    public func handle(_ request: HTTPRequest) -> HTTPResponse {
        let path = request.routePath
        switch path {
        case "/health":
            switch request.method {
            case "GET", "HEAD":
                return health()
            default:
                return methodNotAllowed(allowed: "GET, OPTIONS")
            }

        case "/v1/events":
            switch request.method {
            case "OPTIONS":
                return preflight()
            case "POST":
                return ingest(request)
            default:
                return methodNotAllowed(allowed: "POST, OPTIONS")
            }

        default:
            return jsonError(status: 404, message: "not found", extraHeaders: corsHeaders())
        }
    }

    // MARK: - Endpoints

    public func health() -> HTTPResponse {
        let uptime = max(0, Int(now().timeIntervalSince(startedAt)))
        let object: [String: Any] = [
            "status": "ok",
            "pid": Int(pid),
            "buffered_events": buffer.bufferedCount,
            "uptime_sec": uptime
        ]
        return HTTPResponse.json(status: 200, object: object, headers: corsHeaders())
    }

    public func preflight() -> HTTPResponse {
        HTTPResponse(status: 204, headers: corsHeaders(), body: Data())
    }

    public func ingest(_ request: HTTPRequest) -> HTTPResponse {
        let events: [RawEvent]
        do {
            events = try parser.parseIngestPayload(request.body)
        } catch let error as EventParseError {
            return jsonError(status: 400, message: error.description, extraHeaders: corsHeaders())
        } catch {
            return jsonError(status: 400, message: error.localizedDescription, extraHeaders: corsHeaders())
        }

        guard !events.isEmpty else {
            return jsonError(
                status: 400,
                message: "no events supplied",
                extraHeaders: corsHeaders()
            )
        }

        buffer.append(contentsOf: events)
        return HTTPResponse.json(
            status: 202,
            object: ["accepted": events.count],
            headers: corsHeaders()
        )
    }

    // MARK: - Helpers

    private func corsHeaders() -> [String: String] {
        [
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type"
        ]
    }

    private func methodNotAllowed(allowed: String) -> HTTPResponse {
        var headers = corsHeaders()
        headers["Allow"] = allowed
        return jsonError(status: 405, message: "method not allowed", extraHeaders: headers)
    }

    private func jsonError(status: Int, message: String, extraHeaders: [String: String] = [:]) -> HTTPResponse {
        HTTPResponse.json(
            status: status,
            object: ["error": message],
            headers: extraHeaders
        )
    }
}