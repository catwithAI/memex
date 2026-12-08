import Darwin
import Foundation

/// Lightweight loopback HTTP/1.1 server for browser-extension ingestion.
///
/// One request per connection; responses are written with partial-write support
/// and the connection is closed afterwards.
public final class HTTPServer: @unchecked Sendable {
    private static let maxRequestBytes = HTTPRequestParser.maxHeaderBytes + HTTPRequestParser.maxBodyBytes

    private let requestedPort: UInt16
    private let router: HTTPRouter
    private let onError: (@Sendable (Error) -> Void)?

    private let queue: DispatchQueue
    private let queueKey = DispatchSpecificKey<Void>()
    private let stateLock = NSLock()

    private var listenFD: Int32 = -1
    private var acceptSource: DispatchSourceRead?
    private var clients: [Int32: Client] = [:]
    private var boundPortValue: UInt16?

    private final class Client {
        let fd: Int32
        var buffer = Data()
        var pendingWrite = Data()
        var readSource: DispatchSourceRead?
        var writeSource: DispatchSourceWrite?
        var responseStarted = false
        var closed = false

        init(fd: Int32) {
            self.fd = fd
        }
    }

    public init(
        port: UInt16,
        router: HTTPRouter,
        onError: (@Sendable (Error) -> Void)? = nil
    ) {
        self.requestedPort = port
        self.router = router
        self.onError = onError
        self.queue = DispatchQueue(label: "com.memex.daemon.http", qos: .utility)
        self.queue.setSpecific(key: queueKey, value: ())
    }

    /// The port actually bound (useful when `port == 0`).
    public var boundPort: UInt16? {
        stateLock.lock()
        defer { stateLock.unlock() }
        return boundPortValue
    }

    // MARK: - Lifecycle

    public func start() throws {
        try runOnQueue {
            guard listenFD < 0 else { return }
            let (fd, port) = try SocketSupport.makeLoopbackListener(port: requestedPort)
            listenFD = fd
            stateLock.lock()
            boundPortValue = port
            stateLock.unlock()

            let source = DispatchSource.makeReadSource(fileDescriptor: fd, queue: queue)
            source.setEventHandler { [weak self] in self?.acceptClients() }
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
                onError?(SocketError(operation: "accept(http)", code: code))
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
            source.setEventHandler { [weak self] in self?.readClient(clientFD) }
            client.readSource = source
            source.resume()
        }
    }

    // MARK: - Reading

    private func readClient(_ fd: Int32) {
        guard let client = clients[fd], !client.closed, !client.responseStarted else { return }
        var scratch = [UInt8](repeating: 0, count: 64 * 1024)

        readLoop: while true {
            let count = read(fd, &scratch, scratch.count)
            if count > 0 {
                client.buffer.append(contentsOf: scratch[0..<Int(count)])
                if client.buffer.count > Self.maxRequestBytes {
                    respond(client, with: HTTPResponse.json(
                        status: 413,
                        object: ["error": "request too large"]
                    ))
                    return
                }
                let parsed: HTTPRequestParser.ParseResult
                do {
                    parsed = try HTTPRequestParser.parse(client.buffer)
                } catch let error as HTTPParseError {
                    let status = (error == .headersTooLarge || error == .bodyTooLarge) ? 413 : 400
                    respond(client, with: .json(status: status, object: ["error": error.description]))
                    return
                } catch {
                    respond(client, with: .json(status: 400, object: ["error": error.localizedDescription]))
                    return
                }

                switch parsed {
                case .complete(let request, _):
                    respond(client, with: router.handle(request))
                    return
                case .incomplete:
                    break
                }
            } else if count == 0 {
                // Peer closed before sending a complete request.
                closeClient(fd)
                return
            } else {
                let code = errno
                if code == EAGAIN || code == EWOULDBLOCK {
                    break readLoop
                }
                if code == EINTR {
                    continue
                }
                onError?(SocketError(operation: "read(http)", code: code))
                closeClient(fd)
                return
            }
        }
    }

    // MARK: - Writing

    private func respond(_ client: Client, with response: HTTPResponse) {
        guard !client.responseStarted, !client.closed else { return }
        client.responseStarted = true
        client.readSource?.setEventHandler {}
        client.readSource?.cancel()
        client.readSource = nil
        client.pendingWrite = response.serialized()
        flushWrite(client)
    }

    private func flushWrite(_ client: Client) {
        guard !client.closed else { return }
        while !client.pendingWrite.isEmpty {
            let written = client.pendingWrite.withUnsafeBytes { raw -> Int in
                guard let base = raw.baseAddress else { return 0 }
                return write(client.fd, base, raw.count)
            }

            if written > 0 {
                client.pendingWrite.removeFirst(written)
            } else if written == 0 {
                registerWriteSource(client)
                return
            } else {
                let code = errno
                if code == EINTR {
                    continue
                }
                if code == EAGAIN || code == EWOULDBLOCK {
                    registerWriteSource(client)
                    return
                }
                onError?(SocketError(operation: "write(http)", code: code))
                closeClient(client.fd)
                return
            }
        }

        client.writeSource?.setEventHandler {}
        client.writeSource?.cancel()
        client.writeSource = nil
        closeClient(client.fd)
    }

    private func registerWriteSource(_ client: Client) {
        guard client.writeSource == nil, !client.closed else { return }
        let source = DispatchSource.makeWriteSource(fileDescriptor: client.fd, queue: queue)
        source.setEventHandler { [weak self] in self?.flushWrite(client) }
        client.writeSource = source
        source.resume()
    }

    private func closeClient(_ fd: Int32) {
        guard let client = clients.removeValue(forKey: fd) else { return }
        client.closed = true
        client.readSource?.setEventHandler {}
        client.readSource?.cancel()
        client.readSource = nil
        client.writeSource?.setEventHandler {}
        client.writeSource?.cancel()
        client.writeSource = nil
        close(fd)
    }

    private func runOnQueue<T>(_ body: () throws -> T) rethrows -> T {
        if DispatchQueue.getSpecific(key: queueKey) != nil {
            return try body()
        }
        return try queue.sync(execute: body)
    }
}