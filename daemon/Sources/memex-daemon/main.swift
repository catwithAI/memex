import Darwin
import Foundation
import MemexDaemonCore

/// Serializes signal-triggered shutdown so a double Ctrl-C cannot race.
final class ShutdownCoordinator: @unchecked Sendable {
    private let lock = NSLock()
    private var triggered = false
    private let daemon: MemexDaemon
    private let log: DaemonLog

    init(daemon: MemexDaemon, log: DaemonLog) {
        self.daemon = daemon
        self.log = log
    }

    func shutdown(reason: String) -> Never {
        lock.lock()
        if triggered {
            lock.unlock()
            exit(0)
        }
        triggered = true
        lock.unlock()

        log.info("shutting down (\(reason))")
        daemon.stop()
        log.info("shutdown complete")
        exit(0)
    }
}

let executableName = "memex-daemon"
let arguments = Array(CommandLine.arguments.dropFirst())

if arguments.contains("--help") || arguments.contains("-h") {
    print(Configuration.usageText(executableName: executableName))
    exit(0)
}

if arguments.contains("--version") {
    print("\(executableName) \(MemexDaemon.version)")
    exit(0)
}

let configuration: Configuration
do {
    configuration = try Configuration.load(arguments: arguments)
} catch {
    let message = "\(executableName): \(error)\n\n\(Configuration.usageText(executableName: executableName))\n"
    FileHandle.standardError.write(Data(message.utf8))
    exit(2)
}

let log = DaemonLog(fileURL: URL(fileURLWithPath: configuration.logPath))
let daemon = MemexDaemon(configuration: configuration, log: log)

// Writing to a socket closed by the peer must not kill the daemon.
signal(SIGPIPE, SIG_IGN)

do {
    try daemon.start()
} catch {
    log.error("failed to start: \(error)")
    exit(1)
}

log.info(
    "memex-daemon \(MemexDaemon.version) started pid=\(getpid()) "
        + "http=127.0.0.1:\(daemon.httpPort) socket=\(configuration.socketPath) "
        + "data_dir=\(configuration.dataDirectory.path) monitors=\(configuration.monitorsEnabled)"
)

let coordinator = ShutdownCoordinator(daemon: daemon, log: log)
var signalSources: [DispatchSourceSignal] = []

for signalNumber in [SIGINT, SIGTERM] {
    signal(signalNumber, SIG_IGN)
    let source = DispatchSource.makeSignalSource(signal: signalNumber, queue: .main)
    source.setEventHandler {
        coordinator.shutdown(reason: signalNumber == SIGINT ? "SIGINT" : "SIGTERM")
    }
    source.resume()
    signalSources.append(source)
}

withExtendedLifetime(signalSources) {
    RunLoop.main.run()
}