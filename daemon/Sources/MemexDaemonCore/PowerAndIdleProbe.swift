import CoreGraphics
import Foundation
import IOKit.ps

/// A snapshot of the two inputs that gate OCR: power source and idle time.
public struct PowerAndIdle: Equatable, Sendable {
    public var isOnACPower: Bool
    public var idleSeconds: TimeInterval

    public init(isOnACPower: Bool, idleSeconds: TimeInterval) {
        self.isOnACPower = isOnACPower
        self.idleSeconds = idleSeconds
    }
}

/// Closure-injectable power/idle probe. `SystemPowerProbe` supplies the real
/// macOS values; tests pass deterministic closures.
public struct PowerAndIdleProbe: Sendable {
    public typealias PowerProvider = @Sendable () -> Bool
    public typealias IdleProvider = @Sendable () -> TimeInterval

    private let powerProvider: PowerProvider
    private let idleProvider: IdleProvider

    public init(
        isOnACPower: @escaping PowerProvider,
        idleSeconds: @escaping IdleProvider
    ) {
        self.powerProvider = isOnACPower
        self.idleProvider = idleSeconds
    }

    public var isOnACPower: Bool { powerProvider() }
    public var idleSeconds: TimeInterval { idleProvider() }

    public func snapshot() -> PowerAndIdle {
        PowerAndIdle(isOnACPower: powerProvider(), idleSeconds: idleProvider())
    }

    public static let system = PowerAndIdleProbe(
        isOnACPower: SystemPowerProbe.isOnACPower,
        idleSeconds: SystemPowerProbe.idleSeconds
    )
}

/// Real IOKit / CoreGraphics probes.
public enum SystemPowerProbe {
    /// True when the machine is running from wall power (or has no battery).
    public static func isOnACPower() -> Bool {
        guard let info = IOPSCopyPowerSourcesInfo()?.takeRetainedValue() else {
            return true
        }
        guard let type = IOPSGetProvidingPowerSourceType(info)?.takeUnretainedValue() else {
            return true
        }
        return (type as String) == (kIOPSACPowerValue as String)
    }

    /// Seconds since the last combined-session HID event.
    public static func idleSeconds() -> TimeInterval {
        guard let anyInput = CGEventType(rawValue: ~0) else { return 0 }
        return CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: anyInput)
    }
}