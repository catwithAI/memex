import Foundation

public struct HTTPRequest: Equatable, Sendable {
    public var method: String
    public var path: String
    public var version: String
    /// Header names are lowercased.
    public var headers: [String: String]
    public var body: Data

    public init(
        method: String,
        path: String,
        version: String = "HTTP/1.1",
        headers: [String: String] = [:],
        body: Data = Data()
    ) {
        self.method = method
        self.path = path
        self.version = version
        self.headers = headers
        self.body = body
    }

    public func header(_ name: String) -> String? {
        headers[name.lowercased()]
    }

    /// Path without query string or fragment.
    public var routePath: String {
        var path = self.path
        if let index = path.firstIndex(where: { $0 == "?" || $0 == "#" }) {
            path = String(path[..<index])
        }
        return path
    }
}

public enum HTTPParseError: Error, Equatable, CustomStringConvertible {
    case malformedRequestLine
    case malformedHeader(String)
    case headersTooLarge
    case bodyTooLarge
    case invalidContentLength(String)
    case unsupportedTransferEncoding(String)

    public var description: String {
        switch self {
        case .malformedRequestLine:
            return "malformed HTTP request line"
        case .malformedHeader(let line):
            return "malformed HTTP header: \(line)"
        case .headersTooLarge:
            return "HTTP headers exceed the size limit"
        case .bodyTooLarge:
            return "HTTP body exceeds the size limit"
        case .invalidContentLength(let value):
            return "invalid Content-Length header: \(value)"
        case .unsupportedTransferEncoding(let value):
            return "unsupported Transfer-Encoding: \(value)"
        }
    }
}

/// Incremental HTTP/1.1 request framing for the loopback ingestion server.
public enum HTTPRequestParser {
    public static let maxHeaderBytes = 64 * 1024
    public static let maxBodyBytes = 4 * 1024 * 1024

    public enum ParseResult: Equatable, Sendable {
        case incomplete
        case complete(HTTPRequest, consumedBytes: Int)
    }

    public static func parse(_ data: Data) throws -> ParseResult {
        guard let boundary = headerBoundary(in: data) else {
            if data.count > maxHeaderBytes {
                throw HTTPParseError.headersTooLarge
            }
            return .incomplete
        }

        let headerBytes = data[data.startIndex..<boundary.headerEnd]
        if headerBytes.count > maxHeaderBytes {
            throw HTTPParseError.headersTooLarge
        }

        let headerText = String(decoding: headerBytes, as: UTF8.self)
        let lines = headerText
            .components(separatedBy: .newlines)
            .map { $0.trimmingCharacters(in: .whitespaces) }
        guard let requestLine = lines.first, !requestLine.isEmpty else {
            throw HTTPParseError.malformedRequestLine
        }

        let parts = requestLine.split(whereSeparator: { $0 == " " || $0 == "\t" })
        guard parts.count >= 3 else {
            throw HTTPParseError.malformedRequestLine
        }
        let method = String(parts[0])
        let path = String(parts[1])
        let version = String(parts[2])
        guard version.hasPrefix("HTTP/"), !method.isEmpty, !path.isEmpty else {
            throw HTTPParseError.malformedRequestLine
        }

        var headers: [String: String] = [:]
        for line in lines.dropFirst() where !line.isEmpty {
            guard let colon = line.firstIndex(of: ":") else {
                throw HTTPParseError.malformedHeader(line)
            }
            let name = line[..<colon].trimmingCharacters(in: .whitespaces).lowercased()
            let value = line[line.index(after: colon)...].trimmingCharacters(in: .whitespaces)
            guard !name.isEmpty else {
                throw HTTPParseError.malformedHeader(line)
            }
            if let existing = headers[name] {
                headers[name] = existing + ", " + value
            } else {
                headers[name] = value
            }
        }

        if let transferEncoding = headers["transfer-encoding"],
           transferEncoding.lowercased() != "identity" {
            throw HTTPParseError.unsupportedTransferEncoding(transferEncoding)
        }

        var contentLength = 0
        if let rawLength = headers["content-length"] {
            guard let parsed = Int(rawLength.trimmingCharacters(in: .whitespaces)), parsed >= 0 else {
                throw HTTPParseError.invalidContentLength(rawLength)
            }
            guard parsed <= maxBodyBytes else {
                throw HTTPParseError.bodyTooLarge
            }
            contentLength = parsed
        }

        let headerLength = data.distance(from: data.startIndex, to: boundary.bodyStart)
        let availableBody = data.count - headerLength
        if availableBody < contentLength {
            if contentLength > maxBodyBytes {
                throw HTTPParseError.bodyTooLarge
            }
            return .incomplete
        }

        let bodyEnd = data.index(boundary.bodyStart, offsetBy: contentLength)
        let body = Data(data[boundary.bodyStart..<bodyEnd])
        let request = HTTPRequest(
            method: method,
            path: path,
            version: version,
            headers: headers,
            body: body
        )
        return .complete(request, consumedBytes: headerLength + contentLength)
    }

    private static func headerBoundary(in data: Data) -> (headerEnd: Data.Index, bodyStart: Data.Index)? {
        let crlf = data.range(of: Data("\r\n\r\n".utf8))
        let lf = data.range(of: Data("\n\n".utf8))

        switch (crlf, lf) {
        case let (crlf?, lf?):
            if crlf.lowerBound <= lf.lowerBound {
                return (crlf.lowerBound, crlf.upperBound)
            }
            return (lf.lowerBound, lf.upperBound)
        case let (crlf?, nil):
            return (crlf.lowerBound, crlf.upperBound)
        case let (nil, lf?):
            return (lf.lowerBound, lf.upperBound)
        case (nil, nil):
            return nil
        }
    }
}

public struct HTTPResponse: Equatable, Sendable {
    public var status: Int
    public var headers: [String: String]
    public var body: Data

    public init(status: Int, headers: [String: String] = [:], body: Data = Data()) {
        self.status = status
        self.headers = headers
        self.body = body
    }

    public static func json(
        status: Int,
        object: [String: Any],
        headers: [String: String] = [:]
    ) -> HTTPResponse {
        let data = (try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys]))
            ?? Data("{}".utf8)
        var merged = headers
        merged["Content-Type"] = "application/json; charset=utf-8"
        return HTTPResponse(status: status, headers: merged, body: data)
    }

    public static func reasonPhrase(for status: Int) -> String {
        switch status {
        case 200: return "OK"
        case 201: return "Created"
        case 202: return "Accepted"
        case 204: return "No Content"
        case 400: return "Bad Request"
        case 404: return "Not Found"
        case 405: return "Method Not Allowed"
        case 413: return "Payload Too Large"
        case 500: return "Internal Server Error"
        case 503: return "Service Unavailable"
        default: return "Status \(status)"
        }
    }

    public var reasonPhrase: String { Self.reasonPhrase(for: status) }

    public func serialized() -> Data {
        var merged = headers
        if merged["Content-Length"] == nil {
            merged["Content-Length"] = String(body.count)
        }
        if merged["Connection"] == nil {
            merged["Connection"] = "close"
        }

        var head = "HTTP/1.1 \(status) \(reasonPhrase)\r\n"
        for (name, value) in merged.sorted(by: { $0.key < $1.key }) {
            head += "\(name): \(value)\r\n"
        }
        head += "\r\n"

        var output = Data(head.utf8)
        output.append(body)
        return output
    }
}