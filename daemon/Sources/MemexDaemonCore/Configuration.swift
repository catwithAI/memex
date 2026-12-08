import Foundation

/// Runtime configuration, resolved from defaults, environment variables and
/// command-line flags (flags win over environment variables).
public struct Configuration: Equatable, Sendable {
    public static let defaultDataDirectoryName = ".memex"
    public static let defaultHTTPPort: UInt16 = 41937
    public static let defaultFlushInterval: TimeInterval = 10

    public var dataDirectory: URL
    public var httpPort: UInt16
    public var flushInterval: TimeInterval
    public var monitorsEnabled: Bool
    public var visualCapture: VisualCaptureConfig

    public init(
        dataDirectory: URL,
        httpPort: UInt16 = Configuration.defaultHTTPPort,
        flushInterval: TimeInterval = Configuration.defaultFlushInterval,
        monitorsEnabled: Bool = true,
        visualCapture: VisualCaptureConfig = .default
    ) {
        self.dataDirectory = dataDirectory
        self.httpPort = httpPort
        self.flushInterval = flushInterval
        self.monitorsEnabled = monitorsEnabled
        self.visualCapture = visualCapture
    }

    public var databasePath: String {
        dataDirectory.appendingPathComponent("raw.db").path
    }

    public var socketPath: String {
        dataDirectory.appendingPathComponent("memex.sock").path
    }

    public var logPath: String {
        dataDirectory.appendingPathComponent("daemon.log").path
    }

    /// Resolves configuration with `flags > environment > defaults` precedence.
    public static func load(
        environment: [String: String] = ProcessInfo.processInfo.environment,
        arguments: [String] = Array(CommandLine.arguments.dropFirst()),
        homeDirectory: String = FileManager.default.homeDirectoryForCurrentUser.path
    ) throws -> Configuration {
        var dataDirectoryOverride: String?
        var portOverride: UInt16?
        var flushOverride: TimeInterval?
        var monitorsEnabled = true

        var index = 0
        while index < arguments.count {
            let argument = arguments[index]
            switch argument {
            case "--no-monitors":
                monitorsEnabled = false
                index += 1

            case "--no-visual-capture":
                // Parsed again by VisualCaptureConfig.load once the data
                // directory is known; accepted here so the CLI stays coherent.
                index += 1

            case "--data-dir", "--data-directory":
                guard index + 1 < arguments.count else {
                    throw ConfigurationError.missingValue(argument)
                }
                dataDirectoryOverride = arguments[index + 1]
                index += 2

            case "--http-port", "--port":
                guard index + 1 < arguments.count else {
                    throw ConfigurationError.missingValue(argument)
                }
                portOverride = try parsePort(arguments[index + 1], origin: argument)
                index += 2

            case "--flush-interval", "--flush-interval-sec":
                guard index + 1 < arguments.count else {
                    throw ConfigurationError.missingValue(argument)
                }
                flushOverride = try parseFlushInterval(arguments[index + 1], origin: argument)
                index += 2

            default:
                if let (name, value) = splitInlineOption(argument) {
                    switch name {
                    case "--data-dir", "--data-directory":
                        dataDirectoryOverride = value
                    case "--http-port", "--port":
                        portOverride = try parsePort(value, origin: name)
                    case "--flush-interval", "--flush-interval-sec":
                        flushOverride = try parseFlushInterval(value, origin: name)
                    default:
                        throw ConfigurationError.unknownArgument(argument)
                    }
                    index += 1
                } else {
                    throw ConfigurationError.unknownArgument(argument)
                }
            }
        }

        let rawDataDirectory = dataDirectoryOverride
            ?? environment["MEMEX_DATA_DIR"]
            ?? "~/\(Self.defaultDataDirectoryName)"
        let expandedDirectory = try expandTilde(rawDataDirectory, homeDirectory: homeDirectory)
        guard !expandedDirectory.isEmpty else {
            throw ConfigurationError.invalidValue(
                "--data-dir",
                "data directory must not be empty"
            )
        }

        let port: UInt16
        if let portOverride {
            port = portOverride
        } else if let rawPort = environment["MEMEX_HTTP_PORT"], !rawPort.isEmpty {
            port = try parsePort(rawPort, origin: "MEMEX_HTTP_PORT")
        } else {
            port = Self.defaultHTTPPort
        }

        let flushInterval: TimeInterval
        if let flushOverride {
            flushInterval = flushOverride
        } else if let rawInterval = environment["MEMEX_FLUSH_INTERVAL_SEC"], !rawInterval.isEmpty {
            flushInterval = try parseFlushInterval(rawInterval, origin: "MEMEX_FLUSH_INTERVAL_SEC")
        } else {
            flushInterval = Self.defaultFlushInterval
        }

        let visualCapture = VisualCaptureConfig.load(
            dataDirectory: URL(fileURLWithPath: expandedDirectory, isDirectory: true),
            environment: environment,
            arguments: arguments
        )

        return Configuration(
            dataDirectory: URL(fileURLWithPath: expandedDirectory, isDirectory: true),
            httpPort: port,
            flushInterval: flushInterval,
            monitorsEnabled: monitorsEnabled,
            visualCapture: visualCapture
        )
    }

    public static func usageText(executableName: String = "memex-daemon") -> String {
        """
        Usage: \(executableName) [options]

        Options:
          --data-dir <path>         Data directory (default: ~/.memex, env MEMEX_DATA_DIR)
          --http-port <port>        HTTP port on 127.0.0.1 (default: 41937, env MEMEX_HTTP_PORT)
          --flush-interval <sec>    SQLite flush interval (default: 10, env MEMEX_FLUSH_INTERVAL_SEC)
          --no-monitors             Disable NSWorkspace / AX / clipboard monitors
          --no-visual-capture       Disable Office/IM window capture + OCR
                                    (env MEMEX_VISUAL_CAPTURE=0, MEMEX_OCR_ALWAYS=1)
          -h, --help                Show this help
          --version                 Show version
        """
    }

    private static func splitInlineOption(_ argument: String) -> (name: String, value: String)? {
        guard argument.hasPrefix("--"), let separator = argument.firstIndex(of: "=") else {
            return nil
        }
        let name = String(argument[..<separator])
        let value = String(argument[argument.index(after: separator)...])
        return (name, value)
    }

    private static func expandTilde(_ path: String, homeDirectory: String) throws -> String {
        if path == "~" {
            return homeDirectory
        }
        if path.hasPrefix("~/") {
            return homeDirectory + String(path.dropFirst())
        }
        if path.hasPrefix("~") {
            throw ConfigurationError.invalidValue(
                "--data-dir",
                "cannot expand tilde in '\(path)'"
            )
        }
        return path
    }

    private static func parsePort(_ raw: String, origin: String) throws -> UInt16 {
        guard let value = Int(raw.trimmingCharacters(in: .whitespaces)), (0...65535).contains(value) else {
            throw ConfigurationError.invalidValue(
                origin,
                "'\(raw)' is not a valid port (expected 0-65535)"
            )
        }
        return UInt16(value)
    }

    private static func parseFlushInterval(_ raw: String, origin: String) throws -> TimeInterval {
        guard let value = TimeInterval(raw.trimmingCharacters(in: .whitespaces)), value > 0 else {
            throw ConfigurationError.invalidValue(
                origin,
                "'\(raw)' is not a valid flush interval (expected a positive number of seconds)"
            )
        }
        return value
    }
}

public enum ConfigurationError: Error, Equatable, CustomStringConvertible {
    case unknownArgument(String)
    case missingValue(String)
    case invalidValue(String, String)

    public var description: String {
        switch self {
        case .unknownArgument(let argument):
            return "unknown argument '\(argument)'"
        case .missingValue(let option):
            return "missing value for '\(option)'"
        case .invalidValue(let option, let reason):
            return "invalid value for '\(option)': \(reason)"
        }
    }
}