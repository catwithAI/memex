import Darwin
import Foundation
import SQLite3

@testable import MemexDaemonCore

enum TestSupport {
    /// Short temp directory (Unix socket paths must stay under ~104 bytes).
    static func makeTempDataDirectory() throws -> URL {
        let name = "mx-" + UUID().uuidString.prefix(8)
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent(String(name), isDirectory: true)
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        return url
    }

    static func remove(_ url: URL) {
        try? FileManager.default.removeItem(at: url)
    }

    static func makeStore(in directory: URL) throws -> SQLiteStore {
        try SQLiteStore(path: directory.appendingPathComponent("raw.db").path)
    }

    @discardableResult
    static func waitUntil(
        timeout: TimeInterval = 5,
        interval: TimeInterval = 0.02,
        _ condition: () -> Bool
    ) -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if condition() { return true }
            Thread.sleep(forTimeInterval: interval)
        }
        return condition()
    }

    static func jsonObject(_ data: Data) throws -> [String: Any] {
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw TestError.notJSONObject
        }
        return object
    }

    static func jsonBody(of response: HTTPResponse) throws -> [String: Any] {
        try jsonObject(response.body)
    }

    /// Reads the event count through an independent read-only connection so a
    /// test can observe a running daemon's WAL without touching its writer.
    static func readEventCount(at path: String) -> Int {
        var handle: OpaquePointer?
        guard sqlite3_open_v2(path, &handle, SQLITE_OPEN_READONLY, nil) == SQLITE_OK, let handle else {
            if let handle { sqlite3_close(handle) }
            return -1
        }
        defer { sqlite3_close(handle) }
        sqlite3_busy_timeout(handle, 5_000)

        var statement: OpaquePointer?
        guard sqlite3_prepare_v2(handle, "SELECT COUNT(*) FROM events;", -1, &statement, nil) == SQLITE_OK,
              let statement
        else {
            return -1
        }
        defer { sqlite3_finalize(statement) }
        guard sqlite3_step(statement) == SQLITE_ROW else { return -1 }
        return Int(sqlite3_column_int64(statement, 0))
    }

    enum TestError: Error {
        case notJSONObject
        case socket(String)
        case unexpectedResponse(String)
    }
}

/// Mutable clock for deterministic tests.
final class ManualClock: @unchecked Sendable {
    private let lock = NSLock()
    private var value: Int64

    init(_ value: Int64) {
        self.value = value
    }

    func set(_ newValue: Int64) {
        lock.lock()
        value = newValue
        lock.unlock()
    }

    func advance(_ delta: Int64) {
        lock.lock()
        value += delta
        lock.unlock()
    }

    func read() -> Int64 {
        lock.lock()
        defer { lock.unlock() }
        return value
    }

    var clock: @Sendable () -> Int64 {
        { self.read() }
    }
}

/// Mutable box for injected monitor providers.
final class TestBox<Value>: @unchecked Sendable {
    private let lock = NSLock()
    private var stored: Value

    init(_ value: Value) {
        self.stored = value
    }

    var value: Value {
        get {
            lock.lock()
            defer { lock.unlock() }
            return stored
        }
        set {
            lock.lock()
            stored = newValue
            lock.unlock()
        }
    }
}

// MARK: - Fixtures

/// Temp data directory + open store, cleaned up when the fixture is released.
final class StoreFixture: @unchecked Sendable {
    let directory: URL
    let store: SQLiteStore

    init() throws {
        directory = try TestSupport.makeTempDataDirectory()
        store = try TestSupport.makeStore(in: directory)
    }

    var databasePath: String {
        directory.appendingPathComponent("raw.db").path
    }

    deinit {
        store.close()
        TestSupport.remove(directory)
    }
}

/// Temp data directory + store + event buffer (not started unless a test asks).
final class BufferFixture: @unchecked Sendable {
    let directory: URL
    let store: SQLiteStore
    let buffer: EventBuffer

    init(flushInterval: TimeInterval = 600, threshold: Int = EventBuffer.defaultThreshold) throws {
        directory = try TestSupport.makeTempDataDirectory()
        store = try SQLiteStore(path: directory.appendingPathComponent("raw.db").path)
        buffer = EventBuffer(store: store, flushInterval: flushInterval, threshold: threshold)
    }

    var databasePath: String {
        directory.appendingPathComponent("raw.db").path
    }

    var socketPath: String {
        directory.appendingPathComponent("memex.sock").path
    }

    deinit {
        buffer.shutdown()
        store.close()
        TestSupport.remove(directory)
    }
}

// MARK: - Raw HTTP client

enum RawHTTPClient {
    static func request(port: UInt16, raw: String) throws -> String {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else {
            throw TestSupport.TestError.socket("socket() failed: \(String(cString: strerror(errno)))")
        }
        defer { close(fd) }

        var timeout = timeval(tv_sec: 5, tv_usec: 0)
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, socklen_t(MemoryLayout<timeval>.size))
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, socklen_t(MemoryLayout<timeval>.size))

        var address = sockaddr_in()
        address.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        address.sin_family = sa_family_t(AF_INET)
        address.sin_port = port.bigEndian
        guard inet_pton(AF_INET, "127.0.0.1", &address.sin_addr) == 1 else {
            throw TestSupport.TestError.socket("inet_pton failed")
        }

        let connectResult = withUnsafePointer(to: &address) { pointer -> Int32 in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { socketAddress in
                connect(fd, socketAddress, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard connectResult == 0 else {
            throw TestSupport.TestError.socket("connect failed: \(String(cString: strerror(errno)))")
        }

        try writeAll(fd: fd, bytes: Array(raw.utf8))

        var response = Data()
        var buffer = [UInt8](repeating: 0, count: 8192)
        while true {
            let count = read(fd, &buffer, buffer.count)
            if count > 0 {
                response.append(contentsOf: buffer[0..<count])
            } else {
                break
            }
        }
        return String(decoding: response, as: UTF8.self)
    }

    static func request(port: UInt16, method: String, path: String, headers: [String: String] = [:], body: String = "") throws -> String {
        var request = "\(method) \(path) HTTP/1.1\r\nHost: 127.0.0.1\r\n"
        var allHeaders = headers
        if !body.isEmpty {
            allHeaders["Content-Length"] = String(body.utf8.count)
        }
        for (name, value) in allHeaders.sorted(by: { $0.key < $1.key }) {
            request += "\(name): \(value)\r\n"
        }
        request += "\r\n"
        request += body
        return try self.request(port: port, raw: request)
    }

    static func statusCode(of response: String) -> Int? {
        guard let firstLine = response.components(separatedBy: "\r\n").first else { return nil }
        let parts = firstLine.split(separator: " ")
        guard parts.count >= 2 else { return nil }
        return Int(parts[1])
    }

    static func body(of response: String) -> String {
        guard let range = response.range(of: "\r\n\r\n") else { return "" }
        return String(response[range.upperBound...])
    }

    static func writeAll(fd: Int32, bytes: [UInt8]) throws {
        var offset = 0
        while offset < bytes.count {
            let written = bytes.withUnsafeBytes { raw -> Int in
                guard let base = raw.baseAddress else { return 0 }
                return write(fd, base + offset, bytes.count - offset)
            }
            if written > 0 {
                offset += written
            } else if written < 0 && errno == EINTR {
                continue
            } else {
                throw TestSupport.TestError.socket("write failed: \(String(cString: strerror(errno)))")
            }
        }
    }
}

// MARK: - Raw Unix socket client

enum RawUnixSocketClient {
    static func send(path: String, payload: String) throws {
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else {
            throw TestSupport.TestError.socket("socket() failed: \(String(cString: strerror(errno)))")
        }
        defer { close(fd) }

        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = Array(path.utf8)
        let sunPathSize = MemoryLayout.size(ofValue: address.sun_path)
        guard pathBytes.count + 1 <= sunPathSize else {
            throw TestSupport.TestError.socket("socket path too long")
        }
        withUnsafeMutablePointer(to: &address.sun_path) { pointer in
            let raw = UnsafeMutableRawPointer(pointer).assumingMemoryBound(to: CChar.self)
            for (index, byte) in pathBytes.enumerated() {
                raw[index] = CChar(bitPattern: byte)
            }
            raw[pathBytes.count] = 0
        }

        let length = socklen_t(MemoryLayout<sockaddr_un>.offset(of: \.sun_path)! + pathBytes.count + 1)
        let connectResult = withUnsafePointer(to: &address) { pointer -> Int32 in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { socketAddress in
                connect(fd, socketAddress, length)
            }
        }
        guard connectResult == 0 else {
            throw TestSupport.TestError.socket("connect(\(path)) failed: \(String(cString: strerror(errno)))")
        }

        try RawHTTPClient.writeAll(fd: fd, bytes: Array(payload.utf8))
    }
}