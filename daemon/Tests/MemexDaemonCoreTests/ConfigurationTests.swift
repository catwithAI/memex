import Foundation
import Testing

@testable import MemexDaemonCore

@Suite struct ConfigurationTests {
    private let home = "/Users/tester"

    @Test func defaults() throws {
        let config = try Configuration.load(environment: [:], arguments: [], homeDirectory: home)

        #expect(config.dataDirectory.path == "/Users/tester/.memex")
        #expect(config.httpPort == 41937)
        #expect(config.flushInterval == 10)
        #expect(config.monitorsEnabled)
        #expect(config.databasePath == "/Users/tester/.memex/raw.db")
        #expect(config.socketPath == "/Users/tester/.memex/memex.sock")
        #expect(config.logPath == "/Users/tester/.memex/daemon.log")
    }

    @Test func environmentOverrides() throws {
        let env = [
            "MEMEX_DATA_DIR": "/var/memex",
            "MEMEX_HTTP_PORT": "5123",
            "MEMEX_FLUSH_INTERVAL_SEC": "2.5"
        ]
        let config = try Configuration.load(environment: env, arguments: [], homeDirectory: home)

        #expect(config.dataDirectory.path == "/var/memex")
        #expect(config.httpPort == 5_123)
        #expect(abs(config.flushInterval - 2.5) < 0.0001)
    }

    @Test func flagsOverrideEnvironment() throws {
        let env = [
            "MEMEX_DATA_DIR": "/var/memex",
            "MEMEX_HTTP_PORT": "5123",
            "MEMEX_FLUSH_INTERVAL_SEC": "2.5"
        ]
        let args = [
            "--data-dir", "/tmp/override",
            "--http-port", "6200",
            "--flush-interval", "1.5",
            "--no-monitors"
        ]
        let config = try Configuration.load(environment: env, arguments: args, homeDirectory: home)

        #expect(config.dataDirectory.path == "/tmp/override")
        #expect(config.httpPort == 6_200)
        #expect(abs(config.flushInterval - 1.5) < 0.0001)
        #expect(!config.monitorsEnabled)
    }

    @Test func inlineFlagSyntax() throws {
        let args = ["--data-dir=/tmp/inline", "--http-port=7777", "--flush-interval=0.5"]
        let config = try Configuration.load(environment: [:], arguments: args, homeDirectory: home)

        #expect(config.dataDirectory.path == "/tmp/inline")
        #expect(config.httpPort == 7_777)
        #expect(abs(config.flushInterval - 0.5) < 0.0001)
    }

    @Test func tildeExpansion() throws {
        let config = try Configuration.load(
            environment: ["MEMEX_DATA_DIR": "~/memex-data"],
            arguments: [],
            homeDirectory: home
        )
        #expect(config.dataDirectory.path == "/Users/tester/memex-data")

        let bare = try Configuration.load(
            environment: ["MEMEX_DATA_DIR": "~"],
            arguments: [],
            homeDirectory: home
        )
        #expect(bare.dataDirectory.path == home)

        #expect(throws: ConfigurationError.self) {
            try Configuration.load(
                environment: ["MEMEX_DATA_DIR": "~bob/memex"],
                arguments: [],
                homeDirectory: home
            )
        }
    }

    @Test func invalidValuesThrow() {
        #expect(throws: ConfigurationError.self) {
            try Configuration.load(environment: ["MEMEX_HTTP_PORT": "not-a-port"], arguments: [], homeDirectory: home)
        }
        #expect(throws: ConfigurationError.self) {
            try Configuration.load(environment: ["MEMEX_HTTP_PORT": "70000"], arguments: [], homeDirectory: home)
        }
        #expect(throws: ConfigurationError.self) {
            try Configuration.load(environment: ["MEMEX_FLUSH_INTERVAL_SEC": "0"], arguments: [], homeDirectory: home)
        }
        #expect(throws: ConfigurationError.self) {
            try Configuration.load(environment: ["MEMEX_FLUSH_INTERVAL_SEC": "-3"], arguments: [], homeDirectory: home)
        }
        #expect(throws: ConfigurationError.self) {
            try Configuration.load(environment: [:], arguments: ["--http-port", "abc"], homeDirectory: home)
        }
        #expect(throws: ConfigurationError.self) {
            try Configuration.load(environment: [:], arguments: ["--data-dir"], homeDirectory: home)
        }
        #expect(throws: ConfigurationError.self) {
            try Configuration.load(environment: [:], arguments: ["--unknown"], homeDirectory: home)
        }
    }

    @Test func portZeroIsAllowedForEphemeralBinding() throws {
        let config = try Configuration.load(
            environment: ["MEMEX_HTTP_PORT": "0"],
            arguments: [],
            homeDirectory: home
        )
        #expect(config.httpPort == 0)
    }

    @Test func usageTextMentionsAllOptions() {
        let usage = Configuration.usageText()
        #expect(usage.contains("MEMEX_DATA_DIR"))
        #expect(usage.contains("MEMEX_HTTP_PORT"))
        #expect(usage.contains("MEMEX_FLUSH_INTERVAL_SEC"))
        #expect(usage.contains("--no-monitors"))
    }
}