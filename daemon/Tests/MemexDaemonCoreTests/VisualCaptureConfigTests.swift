import Foundation
import Testing

@testable import MemexDaemonCore

@Suite struct VisualCaptureConfigTests {
    private func makeDirectory() throws -> URL {
        try TestSupport.makeTempDataDirectory()
    }

    private func writeConfig(_ json: String, in directory: URL) throws {
        try Data(json.utf8).write(to: directory.appendingPathComponent("config.json"))
    }

    @Test func defaultsCoverFeishuDingTalkAndSlack() {
        let config = VisualCaptureConfig.default

        #expect(config.enabled)
        #expect(abs(config.debounceSec - 1.2) < 0.0001)
        #expect(abs(config.minIntervalSec - 5.0) < 0.0001)
        #expect(abs(config.activeHeartbeatSec - 15.0) < 0.0001)
        #expect(config.dhashThreshold == 4)
        #expect(abs(config.jpegQuality - 0.65) < 0.0001)
        #expect(config.deleteAfterOCR)
        #expect(abs(config.ocrIdleThresholdSec - 60.0) < 0.0001)
        #expect(abs(config.ocrPollIntervalSec - 30.0) < 0.0001)
        #expect(config.ocrBatchSize == 4)
        #expect(!config.ocrAlways)

        #expect(config.mode == .axOcr)
        #expect(config.axEnabled)
        #expect(config.aliases == ["dingtalk", "feishu", "slack", "terminal"])
        #expect(config.matchApp(bundleID: "com.electron.lark") == "feishu")
        #expect(config.matchApp(bundleID: "com.electron.lark.iron") == "feishu")
        #expect(config.matchApp(bundleID: "com.bytedance.lark") == "feishu")
        #expect(config.matchApp(bundleID: "com.alibaba.DingTalkMac") == "dingtalk")
        #expect(config.matchApp(bundleID: "com.alibaba.DingTalkMac.lite") == "dingtalk")
        #expect(config.matchApp(bundleID: "com.tinyspeck.slackmacgap") == "slack")
        #expect(config.matchApp(bundleID: "com.apple.Terminal") == "terminal")
        #expect(config.matchApp(bundleID: "com.googlecode.iterm2") == "terminal")
        #expect(config.cropRects["terminal"] == VisualCaptureConfig.defaultCropRects["terminal"])
        #expect(config.matchApp(bundleID: "com.apple.TextEdit") == nil)
        #expect(config.matchApp(bundleID: "") == nil)
    }

    @Test func loadsConfigJSONOverrides() throws {
        let directory = try makeDirectory()
        defer { TestSupport.remove(directory) }

        try writeConfig(
            #"""
            {
              "visual_capture": {
                "enabled": false,
                "mode": "hybrid",
                "ax_enabled": false,
                "vlm_interval_sec": 45.0,
                "vlm_max_width": 960,
                "roi_probe_interval_sec": 1.5,
                "crop_rects": {
                  "terminal": {"x": 0.0, "y": 0.75, "w": 1.0, "h": 0.25}
                },
                "target_apps": {
                  "custom": ["com.example.chat", "com.example.chat", ""]
                },
                "debounce_sec": 0.2,
                "min_interval_sec": 1.0,
                "active_heartbeat_sec": 2.0,
                "dhash_threshold": 7,
                "jpeg_quality": 0.5,
                "delete_after_ocr": false,
                "ocr_idle_threshold_sec": 10.0,
                "ocr_poll_interval_sec": 5.0,
                "ocr_batch_size": 2,
                "ocr_always": true
              }
            }
            """#,
            in: directory
        )

        let config = VisualCaptureConfig.load(
            dataDirectory: directory,
            environment: [:],
            arguments: []
        )

        #expect(!config.enabled)
        #expect(config.mode == .hybrid)
        #expect(!config.axEnabled)
        #expect(abs(config.vlmIntervalSec - 45.0) < 0.0001)
        #expect(config.vlmMaxWidth == 960)
        #expect(abs(config.roiProbeIntervalSec - 1.5) < 0.0001)
        #expect(config.cropRects["terminal"] == CropRect(x: 0.0, y: 0.75, width: 1.0, height: 0.25))
        #expect(config.targetApps == ["custom": ["com.example.chat"]])
        #expect(config.matchApp(bundleID: "com.example.chat") == "custom")
        #expect(config.matchApp(bundleID: "com.electron.lark") == nil)
        #expect(abs(config.debounceSec - 0.2) < 0.0001)
        #expect(abs(config.minIntervalSec - 1.0) < 0.0001)
        #expect(abs(config.activeHeartbeatSec - 2.0) < 0.0001)
        #expect(config.dhashThreshold == 7)
        #expect(abs(config.jpegQuality - 0.5) < 0.0001)
        #expect(!config.deleteAfterOCR)
        #expect(abs(config.ocrIdleThresholdSec - 10.0) < 0.0001)
        #expect(abs(config.ocrPollIntervalSec - 5.0) < 0.0001)
        #expect(config.ocrBatchSize == 2)
        #expect(config.ocrAlways)
    }

    @Test func malformedConfigFallsBackToDefaults() throws {
        let directory = try makeDirectory()
        defer { TestSupport.remove(directory) }
        try writeConfig("{not json", in: directory)

        let config = VisualCaptureConfig.load(
            dataDirectory: directory,
            environment: [:],
            arguments: []
        )
        #expect(config.enabled)
        #expect(config.targetApps == VisualCaptureConfig.defaultTargetApps)
    }

    @Test func environmentOverrides() throws {
        let directory = try makeDirectory()
        defer { TestSupport.remove(directory) }

        let disabled = VisualCaptureConfig.load(
            dataDirectory: directory,
            environment: ["MEMEX_VISUAL_CAPTURE": "0", "MEMEX_OCR_ALWAYS": "1"],
            arguments: []
        )
        #expect(!disabled.enabled)
        #expect(disabled.ocrAlways)

        let enabled = VisualCaptureConfig.load(
            dataDirectory: directory,
            environment: ["MEMEX_VISUAL_CAPTURE": "true", "MEMEX_OCR_ALWAYS": "no"],
            arguments: []
        )
        #expect(enabled.enabled)
        #expect(!enabled.ocrAlways)
    }

    @Test func flagOverridesEnvironment() throws {
        let directory = try makeDirectory()
        defer { TestSupport.remove(directory) }

        let config = VisualCaptureConfig.load(
            dataDirectory: directory,
            environment: ["MEMEX_VISUAL_CAPTURE": "1"],
            arguments: ["--no-visual-capture"]
        )
        #expect(!config.enabled)
    }

    @Test func configurationLoadReadsVisualCaptureFromResolvedDataDirectory() throws {
        let directory = try makeDirectory()
        defer { TestSupport.remove(directory) }
        try writeConfig(
            #"{"visual_capture":{"enabled":true,"ocr_always":true,"ocr_batch_size":9}}"#,
            in: directory
        )

        let config = try Configuration.load(
            environment: ["MEMEX_DATA_DIR": directory.path],
            arguments: [],
            homeDirectory: "/Users/tester"
        )
        #expect(config.dataDirectory.path == directory.path)
        #expect(config.visualCapture.enabled)
        #expect(config.visualCapture.ocrAlways)
        #expect(config.visualCapture.ocrBatchSize == 9)
    }

    @Test func configurationLoadHonorsNoVisualCaptureFlag() throws {
        let directory = try makeDirectory()
        defer { TestSupport.remove(directory) }

        let config = try Configuration.load(
            environment: ["MEMEX_DATA_DIR": directory.path, "MEMEX_VISUAL_CAPTURE": "1"],
            arguments: ["--no-visual-capture"],
            homeDirectory: "/Users/tester"
        )
        #expect(!config.visualCapture.enabled)
    }

    @Test func usageTextMentionsVisualCaptureOptions() {
        let usage = Configuration.usageText()
        #expect(usage.contains("--no-visual-capture"))
        #expect(usage.contains("MEMEX_VISUAL_CAPTURE"))
        #expect(usage.contains("MEMEX_OCR_ALWAYS"))
    }
}