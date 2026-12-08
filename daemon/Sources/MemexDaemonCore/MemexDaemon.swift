import Foundation

public enum DaemonError: Error, CustomStringConvertible {
    case alreadyStopped
    case dataDirectoryUnavailable(path: String, reason: String)

    public var description: String {
        switch self {
        case .alreadyStopped:
            return "daemon has already been stopped"
        case .dataDirectoryUnavailable(let path, let reason):
            return "cannot use data directory '\(path)': \(reason)"
        }
    }
}

/// Wires together the SQLite store, event buffer, ingestion servers and
/// optional macOS monitors.
public final class MemexDaemon: @unchecked Sendable {
    public static let version = "1.0.0"

    public let configuration: Configuration

    private let log: DaemonLog
    private let startedAt = Date()
    private let lock = NSLock()

    private var isStarted = false
    private var isStopped = false

    private var store: SQLiteStore?
    private var buffer: EventBuffer?
    private var spanTracker: SpanTracker?
    private var httpServer: HTTPServer?
    private var unixSocketServer: UnixSocketServer?
    private var workspaceMonitor: WorkspaceMonitor?
    private var clipboardMonitor: ClipboardMonitor?
    private var visualCaptureMonitor: VisualCaptureMonitor?
    private var ocrWorker: OCRWorker?

    public private(set) var httpPort: UInt16 = 0

    public init(configuration: Configuration, log: DaemonLog) {
        self.configuration = configuration
        self.log = log
    }

    public var bufferedEvents: Int {
        buffer?.bufferedCount ?? 0
    }

    public var uptime: TimeInterval {
        Date().timeIntervalSince(startedAt)
    }

    // MARK: - Lifecycle

    public func start() throws {
        lock.lock()
        if isStarted {
            lock.unlock()
            return
        }
        guard !isStopped else {
            lock.unlock()
            throw DaemonError.alreadyStopped
        }
        lock.unlock()

        do {
            try FileManager.default.createDirectory(
                at: configuration.dataDirectory,
                withIntermediateDirectories: true,
                attributes: [.posixPermissions: 0o700]
            )
        } catch {
            throw DaemonError.dataDirectoryUnavailable(
                path: configuration.dataDirectory.path,
                reason: error.localizedDescription
            )
        }

        let store = try SQLiteStore(path: configuration.databasePath)
        let buffer = EventBuffer(
            store: store,
            flushInterval: configuration.flushInterval,
            onError: { [log] error in
                log.error("event flush failed: \(error)")
            }
        )
        buffer.start()

        let parser = EventParser()
        let tracker = SpanTracker()

        let visualCaptureActive = configuration.monitorsEnabled
            && configuration.visualCapture.enabled
        let visualCaptureMonitor: VisualCaptureMonitor?
        let ocrWorker: OCRWorker?
        if visualCaptureActive {
            visualCaptureMonitor = VisualCaptureMonitor(
                store: store,
                config: configuration.visualCapture,
                dataDirectory: configuration.dataDirectory,
                capturer: ScreenCaptureWindowCapturer(log: log),
                log: log
            )
            ocrWorker = OCRWorker(
                store: store,
                config: configuration.visualCapture,
                dataDirectory: configuration.dataDirectory,
                log: log
            )
        } else {
            visualCaptureMonitor = nil
            ocrWorker = nil
        }

        var effectiveVisualCapture = configuration.visualCapture
        effectiveVisualCapture.enabled = visualCaptureActive

        var unixSocketServer: UnixSocketServer?
        var httpServer: HTTPServer?
        do {
            let unix = UnixSocketServer(
                path: configuration.socketPath,
                parser: parser,
                buffer: buffer,
                onError: { [log] error in
                    log.warn("unix socket: \(error)")
                }
            )
            unixSocketServer = unix
            try unix.start()

            let router = HTTPRouter(
                buffer: buffer,
                parser: parser,
                pid: getpid(),
                startedAt: startedAt,
                store: store,
                visualCapture: effectiveVisualCapture,
                ocrWorker: ocrWorker
            )
            let http = HTTPServer(
                port: configuration.httpPort,
                router: router,
                onError: { [log] error in
                    log.warn("http: \(error)")
                }
            )
            httpServer = http
            try http.start()
        } catch {
            unixSocketServer?.stop()
            httpServer?.stop()
            buffer.shutdown()
            store.close()
            throw error
        }

        var workspaceMonitor: WorkspaceMonitor?
        var clipboardMonitor: ClipboardMonitor?
        if configuration.monitorsEnabled {
            let workspace = WorkspaceMonitor(
                tracker: tracker,
                buffer: buffer,
                log: log,
                onFocusSample: { sample in
                    visualCaptureMonitor?.handleFocusSample(sample)
                }
            )
            workspace.start()
            workspaceMonitor = workspace

            let clipboard = ClipboardMonitor(buffer: buffer, log: log)
            clipboard.start()
            clipboardMonitor = clipboard

            visualCaptureMonitor?.start()
            ocrWorker?.start()
        }

        lock.lock()
        self.store = store
        self.buffer = buffer
        self.spanTracker = tracker
        self.unixSocketServer = unixSocketServer
        self.httpServer = httpServer
        self.workspaceMonitor = workspaceMonitor
        self.clipboardMonitor = clipboardMonitor
        self.visualCaptureMonitor = visualCaptureMonitor
        self.ocrWorker = ocrWorker
        self.httpPort = httpServer?.boundPort ?? configuration.httpPort
        self.isStarted = true
        lock.unlock()

        log.info(
            "ingestion ready: socket=\(configuration.socketPath) "
                + "http=127.0.0.1:\(httpPort) db=\(configuration.databasePath)"
        )
    }

    /// Stops monitors, closes servers, flushes pending events and closes the
    /// database. Idempotent and synchronous.
    public func stop() {
        lock.lock()
        if isStopped {
            lock.unlock()
            return
        }
        isStopped = true
        let workspaceMonitor = self.workspaceMonitor
        let clipboardMonitor = self.clipboardMonitor
        let visualCaptureMonitor = self.visualCaptureMonitor
        let ocrWorker = self.ocrWorker
        let unixSocketServer = self.unixSocketServer
        let httpServer = self.httpServer
        let buffer = self.buffer
        let store = self.store
        lock.unlock()

        // The workspace monitor appends its final span here, so it must stop
        // before the buffer is flushed. Visual capture depends on focus
        // samples, so it stops immediately after.
        workspaceMonitor?.stop()
        visualCaptureMonitor?.stop()
        ocrWorker?.stop()
        clipboardMonitor?.stop()
        unixSocketServer?.stop()
        httpServer?.stop()
        buffer?.shutdown()
        store?.close()

        log.info("daemon stopped")
    }
}