import Darwin
import Foundation

/// Lightweight Unix domain socket server for NDJSON ingestion.
///
/// One socket file at `<data_dir>/memex.sock`; every newline-delimited JSON
/// line is parsed into a `RawEvent` and pushed to the event buffer.
public final class UnixSocketServer: @unchecked Sendable {
    private static let maxLineBytes = 4 * 1024 * 1024

    private let path: String
    private let parser: EventParser
    private let buffer: EventBuffer
    private let onError: (@Sendable (Error) -> Void)?

    private let queue: DispatchQueue
    private let queueKey = DispatchSpecificKey<Void>()
    private let lock = NSLock()

    private var listenFD: Int32 = -1
    private var acceptSource: DispatchSourceRead?
    private var clients: [Int32: Client] = [:]

    private final class Client {
        let fd: Int32
        var buffer = Data()
        var source: DispatchSourceRead?

        init(fd: Int32) {
            self.fd = fd
        }
    }

    public init(
        path: String,
        parser: EventParser = EventParser(),
        buffer: EventBuffer,
        onError: (@Sendable (Error) -> Void)? = nil
    ) {
        self.path = path
        self.parser = parser
        self.buffer = buffer
        self.onError = onError
        self.queue = DispatchQueue(label: "com.memex.daemon.unix-socket", qos: .utility)
        self.queue.setSpecific(key: queueKey, value: ())
    }

    public var socketPath: String { path }

    // MARK: - Lifecycle

    public func start() throws {
        try runOnQueue {
            guard listenFD < 0 else { return }

            let directory = URL(fileURLWithPath: path).deletingLastPathComponent()
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)

            // Remove a stale socket left behind by a crash.
            if unlink(path) != 0 && errno != ENOENT {
                throw SocketError(operation: "unlink(\(path))")
            }

            let fd = try SocketSupport.makeUnixListener(path: path)
            _ = chmod(path, 0o600)

            let source = DispatchSource.makeReadSource(fileDescriptor: fd, queue: queue)
            source.setEventHandler { [weak self] in self?.acceptClients() }
            listenFD = fd
            acceptSource = source
            source.resume()
        }
    }

    public func stop() {
        runOnQueue {
            acceptSource?.setEventHandler {}
            acceptSource?.cancel()
            acceptSource = nil

            for fd in Array(clients.keys) {
                closeClient(fd)
            }

            if listenFD >= 0 {
                close(listenFD)
                listenFD = -1
            }
            _ = unlink(path)
        }
    }

    // MARK: - Accepting

    private func acceptClients() {
        guard listenFD >= 0 else { return }
        while true {
            let clientFD = accept(listenFD, nil, nil)
            if clientFD < 0 {
                let code = errno
                if code == EAGAIN || code == EWOULDBLOCK {
                    break
                }
                if code == EINTR {
                    continue
                }
                onError?(SocketError(operation: "accept(unix)", code: code))
                break
            }

            do {
                try SocketSupport.setNonBlocking(clientFD)
                SocketSupport.setNoSigPipe(clientFD)
            } catch {
                close(clientFD)
                onError?(error)
                continue
            }

            let client = Client(fd: clientFD)
            clients[clientFD] = client
            let source = DispatchSource.makeReadSource(fileDescriptor: clientFD, queue: queue)
            source.setEventHandler { [weak self] in self?.readClient(clientFD, flushPartial: true) }
            client.source = source
            source.resume()
        }
    }

    // MARK: - Reading

    private func readClient(_ fd: Int32, flushPartial: Bool) {
        guard let client = clients[fd] else { return }
        var scratch = [UInt8](repeating: 0, count: 64 * 1024)
        var shouldClose = false

        readLoop: while true {
            let count = read(fd, &scratch, scratch.count)
            if count > 0 {
                client.buffer.append(contentsOf: scratch[0..<Int(count)])
                if client.buffer.count > Self.maxLineBytes {
                    onError?(SocketError(operation: "read(unix): line exceeds 4MB", code: EMSGSIZE))
                    shouldClose = true
                    break
                }
                processLines(client)
            } else if count == 0 {
                shouldClose = true
                break readLoop
            } else {
                let code = errno
                if code == EAGAIN || code == EWOULDBLOCK {
                    break readLoop
                }
                if code == EINTR {
                    continue
                }
                onError?(SocketError(operation: "read(unix)", code: code))
                shouldClose = true
                break readLoop
            }
        }

        if flushPartial, shouldClose {
            processLines(client)
        }
        if shouldClose {
            closeClient(fd)
        }
    }

    private func processLines(_ client: Client) {
        while let newline = client.buffer.firstIndex(of: 0x0A) {
            let line = Data(client.buffer[client.buffer.startIndex..<newline])
            client.buffer.removeSubrange(client.buffer.startIndex...newline)
            ingest(line)
        }
    }

    private func ingest(_ line: Data) {
        let result = parser.parseLinesSkippingInvalid(line)
        if !result.events.isEmpty {
            buffer.append(contentsOf: result.events)
        }
        for error in result.errors {
            onError?(error)
        }
    }

    private func closeClient(_ fd: Int32) {
        guard let client = clients.removeValue(forKey: fd) else { return }
        client.source?.setEventHandler {}
        client.source?.cancel()
        client.source = nil
        close(fd)
    }

    private func runOnQueue<T>(_ body: () throws -> T) rethrows -> T {
        if DispatchQueue.getSpecific(key: queueKey) != nil {
            return try body()
        }
        return try queue.sync(execute: body)
    }
}