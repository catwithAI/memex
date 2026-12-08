import Foundation

/// Minimal append-only logger for `<data_dir>/daemon.log`, with light
/// single-file rotation. Never throws: logging problems must not take the
/// daemon down.
public final class DaemonLog: @unchecked Sendable {
    public enum Level: String, Sendable {
        case debug = "DEBUG"
        case info = "INFO"
        case warn = "WARN"
        case error = "ERROR"
    }

    private let lock = NSLock()
    private let fileURL: URL?
    private let mirrorToStderr: Bool
    private let maxBytes: Int
    private let formatter = ISO8601DateFormatter()

    private var handle: FileHandle?
    private var currentSize: Int = 0

    public init(
        fileURL: URL?,
        mirrorToStderr: Bool = true,
        maxBytes: Int = 5 * 1024 * 1024
    ) {
        self.fileURL = fileURL
        self.mirrorToStderr = mirrorToStderr
        self.maxBytes = maxBytes
        self.formatter.formatOptions = [.withInternetDateTime]

        guard let fileURL else { return }
        let directory = fileURL.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        if !FileManager.default.fileExists(atPath: fileURL.path) {
            FileManager.default.createFile(atPath: fileURL.path, contents: nil)
        }
        handle = try? FileHandle(forWritingTo: fileURL)
        if let attributes = try? FileManager.default.attributesOfItem(atPath: fileURL.path),
           let size = attributes[.size] as? Int {
            currentSize = size
        }
        handle?.seekToEndOfFile()
    }

    public func debug(_ message: String) {
        log(.debug, message)
    }

    public func info(_ message: String) {
        log(.info, message)
    }

    public func warn(_ message: String) {
        log(.warn, message)
    }

    public func error(_ message: String) {
        log(.error, message)
    }

    public func log(_ level: Level, _ message: String) {
        let line = "\(formatter.string(from: Date())) [\(level.rawValue)] \(message)\n"
        guard let data = line.data(using: .utf8) else { return }

        lock.lock()
        defer { lock.unlock() }

        if mirrorToStderr, let text = String(data: data, encoding: .utf8) {
            FileHandle.standardError.write(Data(text.utf8))
        }

        guard self.handle != nil else { return }
        rotateIfNeeded()
        guard let handle = self.handle else { return }
        do {
            try handle.write(contentsOf: data)
            currentSize += data.count
        } catch {
            // Give up on file logging rather than spamming errors.
            self.handle = nil
        }
    }

    private func rotateIfNeeded() {
        guard let fileURL, currentSize >= maxBytes else { return }
        handle?.closeFile()
        handle = nil

        let rotatedURL = fileURL.appendingPathExtension("1")
        try? FileManager.default.removeItem(at: rotatedURL)
        try? FileManager.default.moveItem(at: fileURL, to: rotatedURL)
        FileManager.default.createFile(atPath: fileURL.path, contents: nil)
        handle = try? FileHandle(forWritingTo: fileURL)
        handle?.seekToEndOfFile()
        currentSize = 0
    }
}