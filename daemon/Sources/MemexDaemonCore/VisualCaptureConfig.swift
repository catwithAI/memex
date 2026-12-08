import Foundation

/// Configuration for Office/IM visual capture and Apple Vision OCR.
///
/// Values come from (highest precedence first):
/// 1. command-line flags (`--no-visual-capture`)
/// 2. environment variables (`MEMEX_VISUAL_CAPTURE`, `MEMEX_OCR_ALWAYS`)
/// 3. optional `<data_dir>/config.json` `visual_capture` object
/// 4. the defaults below
public struct VisualCaptureConfig: Equatable, Sendable {
    public static let feishuBundleIDs = [
        "com.electron.lark",
        "com.electron.lark.iron",
        "com.bytedance.lark"
    ]
    public static let dingtalkBundleIDs = [
        "com.alibaba.DingTalkMac",
        "com.alibaba.DingTalkMac.lite"
    ]
    public static let slackBundleIDs = [
        "com.tinyspeck.slackmacgap"
    ]

    public static let defaultTargetApps: [String: [String]] = [
        "feishu": feishuBundleIDs,
        "dingtalk": dingtalkBundleIDs,
        "slack": slackBundleIDs
    ]

    public var enabled: Bool
    /// Alias (e.g. `feishu`) -> bundle identifiers.
    public var targetApps: [String: [String]]
    /// Wait this long after a focus/title change before capturing.
    public var debounceSec: TimeInterval
    /// Never attempt two captures closer together than this.
    public var minIntervalSec: TimeInterval
    /// While actively interacting, capture at most once per this interval.
    public var activeHeartbeatSec: TimeInterval
    /// Hamming distance at or below this is considered a duplicate frame.
    public var dhashThreshold: Int
    public var jpegQuality: Double
    public var deleteAfterOCR: Bool
    /// OCR may run when the user has been idle for at least this long.
    public var ocrIdleThresholdSec: TimeInterval
    public var ocrPollIntervalSec: TimeInterval
    public var ocrBatchSize: Int
    /// Ignore the power/idle gate and always run OCR.
    public var ocrAlways: Bool

    public init(
        enabled: Bool = true,
        targetApps: [String: [String]] = VisualCaptureConfig.defaultTargetApps,
        debounceSec: TimeInterval = 1.2,
        minIntervalSec: TimeInterval = 5.0,
        activeHeartbeatSec: TimeInterval = 15.0,
        dhashThreshold: Int = 4,
        jpegQuality: Double = 0.65,
        deleteAfterOCR: Bool = true,
        ocrIdleThresholdSec: TimeInterval = 60.0,
        ocrPollIntervalSec: TimeInterval = 30.0,
        ocrBatchSize: Int = 4,
        ocrAlways: Bool = false
    ) {
        self.enabled = enabled
        self.targetApps = Self.sanitizeTargetApps(targetApps)
        self.debounceSec = max(0, debounceSec)
        self.minIntervalSec = max(0, minIntervalSec)
        self.activeHeartbeatSec = max(0, activeHeartbeatSec)
        self.dhashThreshold = min(64, max(0, dhashThreshold))
        self.jpegQuality = min(1, max(0, jpegQuality))
        self.deleteAfterOCR = deleteAfterOCR
        self.ocrIdleThresholdSec = max(0, ocrIdleThresholdSec)
        self.ocrPollIntervalSec = max(0.1, ocrPollIntervalSec)
        self.ocrBatchSize = max(1, ocrBatchSize)
        self.ocrAlways = ocrAlways
    }

    public static let `default` = VisualCaptureConfig()

    /// Stable ordered aliases (`dingtalk`, `feishu`, `slack`).
    public var aliases: [String] {
        targetApps.keys.sorted()
    }

    /// Returns the alias of the matching target app, or `nil`.
    public func matchApp(bundleID: String) -> String? {
        guard !bundleID.isEmpty else { return nil }
        for alias in aliases {
            if targetApps[alias]?.contains(bundleID) == true {
                return alias
            }
        }
        return nil
    }

    // MARK: - Loading

    /// Loads the optional `visual_capture` object from `<dataDirectory>/config.json`
    /// and applies environment/flag overrides. Malformed config files are ignored
    /// so a bad file can never stop the daemon from starting.
    public static func load(
        dataDirectory: URL,
        environment: [String: String] = ProcessInfo.processInfo.environment,
        arguments: [String] = Array(CommandLine.arguments.dropFirst())
    ) -> VisualCaptureConfig {
        var config = VisualCaptureConfig.default

        if let overrides = readConfigFile(dataDirectory: dataDirectory) {
            apply(overrides, to: &config)
        }

        if let raw = environment["MEMEX_VISUAL_CAPTURE"], let enabled = parseBool(raw) {
            config.enabled = enabled
        }
        if let raw = environment["MEMEX_OCR_ALWAYS"], let always = parseBool(raw) {
            config.ocrAlways = always
        }

        if arguments.contains("--no-visual-capture") {
            config.enabled = false
        }

        return config
    }

    private static func readConfigFile(dataDirectory: URL) -> [String: Any]? {
        let url = dataDirectory.appendingPathComponent("config.json")
        guard let data = try? Data(contentsOf: url) else { return nil }
        guard let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return nil
        }
        return root["visual_capture"] as? [String: Any]
    }

    private static func apply(_ overrides: [String: Any], to config: inout VisualCaptureConfig) {
        if let value = overrides["enabled"] as? Bool {
            config.enabled = value
        }
        if let rawApps = overrides["target_apps"] as? [String: Any] {
            var apps: [String: [String]] = [:]
            for (alias, value) in rawApps {
                guard let list = value as? [Any] else { continue }
                let bundleIDs = list.compactMap { $0 as? String }.filter { !$0.isEmpty }
                apps[alias] = bundleIDs
            }
            config.targetApps = sanitizeTargetApps(apps)
        }
        if let value = number(overrides["debounce_sec"]) {
            config.debounceSec = max(0, value)
        }
        if let value = number(overrides["min_interval_sec"]) {
            config.minIntervalSec = max(0, value)
        }
        if let value = number(overrides["active_heartbeat_sec"]) {
            config.activeHeartbeatSec = max(0, value)
        }
        if let value = number(overrides["dhash_threshold"]) {
            config.dhashThreshold = min(64, max(0, Int(value)))
        }
        if let value = number(overrides["jpeg_quality"]) {
            config.jpegQuality = min(1, max(0, value))
        }
        if let value = overrides["delete_after_ocr"] as? Bool {
            config.deleteAfterOCR = value
        }
        if let value = number(overrides["ocr_idle_threshold_sec"]) {
            config.ocrIdleThresholdSec = max(0, value)
        }
        if let value = number(overrides["ocr_poll_interval_sec"]) {
            config.ocrPollIntervalSec = max(0.1, value)
        }
        if let value = number(overrides["ocr_batch_size"]) {
            config.ocrBatchSize = max(1, Int(value))
        }
        if let value = overrides["ocr_always"] as? Bool {
            config.ocrAlways = value
        }
    }

    private static func number(_ value: Any?) -> Double? {
        if let number = value as? NSNumber { return number.doubleValue }
        if let number = value as? Double { return number }
        if let number = value as? Int { return Double(number) }
        return nil
    }

    private static func parseBool(_ raw: String) -> Bool? {
        switch raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "1", "true", "yes", "on":
            return true
        case "0", "false", "no", "off":
            return false
        default:
            return nil
        }
    }

    private static func sanitizeTargetApps(_ apps: [String: [String]]) -> [String: [String]] {
        var result: [String: [String]] = [:]
        for (alias, bundleIDs) in apps {
            let name = alias.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !name.isEmpty else { continue }
            var seen = Set<String>()
            let cleaned = bundleIDs
                .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
                .filter { !$0.isEmpty && seen.insert($0).inserted }
            result[name] = cleaned
        }
        return result
    }
}