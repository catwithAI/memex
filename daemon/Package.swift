// swift-tools-version: 6.0
import Foundation
import PackageDescription

/// Command Line Tools installations ship Swift Testing in
/// `<CLT>/Library/Developer/Frameworks`, while SwiftPM's default framework search
/// path for a CLT-only toolchain points at `<CLT>/Developer/Library/Frameworks`.
/// With a full Xcode toolchain the default paths work, so the override flags are
/// only applied when Xcode is not present.
let cltFrameworks = "/Library/Developer/CommandLineTools/Library/Developer/Frameworks"

func activeToolchainHasTesting() -> Bool {
    let environment = ProcessInfo.processInfo.environment
    var developerDirectories: [String] = []
    if let developerDirectory = environment["DEVELOPER_DIR"], !developerDirectory.isEmpty {
        developerDirectories.append(developerDirectory)
    }
    developerDirectories.append("/Applications/Xcode.app/Contents/Developer")
    developerDirectories.append("/Applications/Xcode-beta.app/Contents/Developer")
    return developerDirectories.contains { directory in
        FileManager.default.fileExists(
            atPath: directory + "/Platforms/MacOSX.platform/Developer/Library/Frameworks/Testing.framework"
        )
    }
}

let needsCLTFrameworkOverride = !activeToolchainHasTesting()
    && FileManager.default.fileExists(atPath: cltFrameworks + "/Testing.framework")

var testSwiftSettings: [SwiftSetting] = []
var testLinkerSettings: [LinkerSetting] = []
if needsCLTFrameworkOverride {
    testSwiftSettings = [.unsafeFlags(["-F", cltFrameworks])]
    testLinkerSettings = [.unsafeFlags(["-F", cltFrameworks])]
}

let package = Package(
    name: "MemexDaemon",
    platforms: [
        .macOS(.v14)
    ],
    products: [
        .library(name: "MemexDaemonCore", targets: ["MemexDaemonCore"]),
        .executable(name: "memex-daemon", targets: ["memex-daemon"])
    ],
    targets: [
        .target(
            name: "MemexDaemonCore",
            path: "Sources/MemexDaemonCore"
        ),
        .executableTarget(
            name: "memex-daemon",
            dependencies: ["MemexDaemonCore"],
            path: "Sources/memex-daemon"
        ),
        .testTarget(
            name: "MemexDaemonCoreTests",
            dependencies: ["MemexDaemonCore"],
            path: "Tests/MemexDaemonCoreTests",
            swiftSettings: testSwiftSettings,
            linkerSettings: testLinkerSettings
        )
    ]
)