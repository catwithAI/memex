import Darwin
import Foundation

public struct SocketError: Error, Equatable, CustomStringConvertible {
    public let operation: String
    public let code: Int32

    public init(operation: String, code: Int32 = errno) {
        self.operation = operation
        self.code = code
    }

    public var description: String {
        "\(operation) failed: \(String(cString: strerror(code))) (errno \(code))"
    }
}

/// Thin POSIX helpers shared by the Unix socket and HTTP servers.
public enum SocketSupport {
    public static func setNonBlocking(_ fd: Int32) throws {
        let flags = fcntl(fd, F_GETFL, 0)
        guard flags >= 0 else {
            throw SocketError(operation: "fcntl(F_GETFL)")
        }
        guard fcntl(fd, F_SETFL, flags | O_NONBLOCK) >= 0 else {
            throw SocketError(operation: "fcntl(F_SETFL)")
        }
    }

    public static func setNoSigPipe(_ fd: Int32) {
        var enabled: Int32 = 1
        _ = withUnsafePointer(to: &enabled) { pointer in
            setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, pointer, socklen_t(MemoryLayout<Int32>.size))
        }
    }

    /// Binds a non-blocking listening socket to a Unix domain socket path.
    /// The caller is responsible for removing a stale path first.
    public static func makeUnixListener(path: String) throws -> Int32 {
        let pathBytes = Array(path.utf8)
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let sunPathSize = MemoryLayout.size(ofValue: address.sun_path)
        guard pathBytes.count + 1 <= sunPathSize else {
            throw SocketError(operation: "bind(\(path)): path too long", code: ENAMETOOLONG)
        }

        var fd: Int32 = -1
        do {
            fd = socket(AF_UNIX, SOCK_STREAM, 0)
            guard fd >= 0 else { throw SocketError(operation: "socket(AF_UNIX)") }
            try setNonBlocking(fd)
            setNoSigPipe(fd)

            withUnsafeMutablePointer(to: &address.sun_path) { sunPathPointer in
                let raw = UnsafeMutableRawPointer(sunPathPointer).assumingMemoryBound(to: CChar.self)
                raw.initialize(repeating: 0, count: sunPathSize)
                for (index, byte) in pathBytes.enumerated() {
                    raw[index] = CChar(bitPattern: byte)
                }
                raw[pathBytes.count] = 0
            }

            let length = socklen_t(MemoryLayout<sockaddr_un>.offset(of: \.sun_path)! + pathBytes.count + 1)
            let bindResult = withUnsafePointer(to: &address) { pointer -> Int32 in
                pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { socketAddress in
                    bind(fd, socketAddress, length)
                }
            }
            guard bindResult == 0 else {
                throw SocketError(operation: "bind(\(path))")
            }

            guard listen(fd, 64) == 0 else {
                throw SocketError(operation: "listen(\(path))")
            }
        } catch {
            if fd >= 0 {
                close(fd)
            }
            throw error
        }
        return fd
    }

    /// Binds a non-blocking TCP listener on loopback. Port 0 asks the kernel for
    /// an ephemeral port; the actual port is returned.
    public static func makeLoopbackListener(port: UInt16) throws -> (fd: Int32, port: UInt16) {
        var fd: Int32 = -1
        do {
            fd = socket(AF_INET, SOCK_STREAM, 0)
            guard fd >= 0 else { throw SocketError(operation: "socket(AF_INET)") }
            try setNonBlocking(fd)
            setNoSigPipe(fd)

            var reuse: Int32 = 1
            _ = withUnsafePointer(to: &reuse) { pointer in
                setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, pointer, socklen_t(MemoryLayout<Int32>.size))
            }

            var address = sockaddr_in()
            address.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
            address.sin_family = sa_family_t(AF_INET)
            address.sin_port = port.bigEndian
            guard inet_pton(AF_INET, "127.0.0.1", &address.sin_addr) == 1 else {
                throw SocketError(operation: "inet_pton(127.0.0.1)", code: EINVAL)
            }

            let bindResult = withUnsafePointer(to: &address) { pointer -> Int32 in
                pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { socketAddress in
                    bind(fd, socketAddress, socklen_t(MemoryLayout<sockaddr_in>.size))
                }
            }
            guard bindResult == 0 else {
                throw SocketError(operation: "bind(127.0.0.1:\(port))")
            }

            guard listen(fd, 128) == 0 else {
                throw SocketError(operation: "listen(127.0.0.1:\(port))")
            }

            var boundAddress = sockaddr_in()
            var boundLength = socklen_t(MemoryLayout<sockaddr_in>.size)
            let nameResult = withUnsafeMutablePointer(to: &boundAddress) { pointer -> Int32 in
                pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { socketAddress in
                    getsockname(fd, socketAddress, &boundLength)
                }
            }
            guard nameResult == 0 else {
                throw SocketError(operation: "getsockname")
            }
            return (fd, UInt16(bigEndian: boundAddress.sin_port))
        } catch {
            if fd >= 0 {
                close(fd)
            }
            throw error
        }
    }
}