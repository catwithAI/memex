import CoreGraphics
import Foundation
import Testing

@testable import MemexDaemonCore

@Suite struct VisualCaptureMonitorTests {
    private func solidImage(gray: CGFloat = 0.3) throws -> CGImage {
        guard let context = CGContext(
            data: nil,
            width: 120,
            height: 80,
            bitsPerComponent: 8,
            bytesPerRow: 0,
            space: CGColorSpaceCreateDeviceRGB(),
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else {
            throw TestSupport.TestError.unexpectedResponse("could not create CGContext")
        }
        context.setFillColor(CGColor(red: gray, green: gray, blue: gray, alpha: 1))
        context.fill(CGRect(x: 0, y: 0, width: 120, height: 80))
        guard let image = context.makeImage() else {
            throw TestSupport.TestError.unexpectedResponse("could not render image")
        }
        return image
    }

    private func makeConfig() -> VisualCaptureConfig {
        var config = VisualCaptureConfig.default
        config.debounceSec = 0
        config.minIntervalSec = 0
        config.activeHeartbeatSec = 0
        return config
    }

    private func sample(
        _ bundleID: String,
        title: String,
        idle: TimeInterval = 0,
        pid: pid_t = 4242
    ) -> FocusSample {
        FocusSample(
            bundleID: bundleID,
            appName: "Test",
            pid: pid,
            windowTitle: title,
            idleSeconds: idle,
            isIdle: idle >= 300
        )
    }

    @Test func capturesOnceOnFocusAndDeduplicatesIdenticalFrames() throws {
        let fixture = try StoreFixture()
        let image = try solidImage()
        let clock = ManualClock(1_700_000_000_000)
        let monitor = VisualCaptureMonitor(
            store: fixture.store,
            config: makeConfig(),
            dataDirectory: fixture.directory,
            capturer: ClosureWindowCapturer { _ in image },
            now: clock.clock
        )
        monitor.start()
        defer { monitor.stop() }

        monitor.handleFocusSample(sample("com.electron.lark", title: "产品讨论"))
        #expect(TestSupport.waitUntil { monitor.savedFrameCount == 1 })

        let frames = try fixture.store.recentMediaFrames(limit: 10)
        #expect(frames.count == 1)
        let frame = try #require(frames.first)
        #expect(frame.app == "com.electron.lark")
        #expect(frame.windowTitle == "产品讨论")
        #expect(frame.ocrStatus == "pending")
        #expect(frame.phash.count == 16)
        #expect(FileManager.default.fileExists(atPath: frame.filePath))
        #expect(frame.filePath.contains("/media/"))
        #expect(frame.filePath.hasSuffix(".jpg"))

        // Same window and identical pixels: discarded before any disk write.
        clock.advance(1_000)
        monitor.handleFocusSample(sample("com.electron.lark", title: "产品讨论"))
        #expect(TestSupport.waitUntil { monitor.discardedFrameCount == 1 })
        #expect(try fixture.store.mediaFrameCount() == 1)
    }

    @Test func titleSwitchCapturesAgainEvenWithSamePixels() throws {
        let fixture = try StoreFixture()
        let image = try solidImage()
        let clock = ManualClock(1_700_000_000_000)
        let monitor = VisualCaptureMonitor(
            store: fixture.store,
            config: makeConfig(),
            dataDirectory: fixture.directory,
            capturer: ClosureWindowCapturer { _ in image },
            now: clock.clock
        )
        monitor.start()
        defer { monitor.stop() }

        monitor.handleFocusSample(sample("com.electron.lark", title: "chat A"))
        #expect(TestSupport.waitUntil { monitor.savedFrameCount == 1 })

        clock.advance(1_000)
        monitor.handleFocusSample(sample("com.electron.lark", title: "chat B"))
        #expect(TestSupport.waitUntil { monitor.savedFrameCount == 2 })
        #expect(try fixture.store.mediaFrameCount() == 2)
    }

    @Test func ignoresUnmatchedAppsAndIdleHeartbeats() throws {
        let fixture = try StoreFixture()
        let image = try solidImage()
        let clock = ManualClock(1_700_000_000_000)
        let monitor = VisualCaptureMonitor(
            store: fixture.store,
            config: makeConfig(),
            dataDirectory: fixture.directory,
            capturer: ClosureWindowCapturer { _ in image },
            now: clock.clock
        )
        monitor.start()
        defer { monitor.stop() }

        monitor.handleFocusSample(sample("com.apple.TextEdit", title: "notes"))
        Thread.sleep(forTimeInterval: 0.15)
        #expect(monitor.savedFrameCount == 0)
        #expect(try fixture.store.mediaFrameCount() == 0)

        // One active capture, then an idle ping in the same window must not
        // produce a heartbeat capture.
        monitor.handleFocusSample(sample("com.electron.lark", title: "chat"))
        #expect(TestSupport.waitUntil { monitor.savedFrameCount == 1 })

        clock.advance(60_000)
        monitor.handleFocusSample(sample("com.electron.lark", title: "chat", idle: 300))
        Thread.sleep(forTimeInterval: 0.15)
        #expect(monitor.savedFrameCount == 1)
        #expect(try fixture.store.mediaFrameCount() == 1)
    }

    @Test func disabledConfigNeverCaptures() throws {
        let fixture = try StoreFixture()
        let image = try solidImage()
        var config = makeConfig()
        config.enabled = false
        let monitor = VisualCaptureMonitor(
            store: fixture.store,
            config: config,
            dataDirectory: fixture.directory,
            capturer: ClosureWindowCapturer { _ in image }
        )
        monitor.start()
        defer { monitor.stop() }

        monitor.handleFocusSample(sample("com.electron.lark", title: "chat"))
        monitor.stop()
        #expect(monitor.savedFrameCount == 0)
        #expect(try fixture.store.mediaFrameCount() == 0)
    }

    @Test func focusSampleTypeCarriesProbeFields() {
        let sample = FocusSample(
            bundleID: "com.tinyspeck.slackmacgap",
            appName: "Slack",
            pid: 99,
            windowTitle: "general",
            idleSeconds: 12.5,
            isIdle: false
        )
        #expect(sample.bundleID == "com.tinyspeck.slackmacgap")
        #expect(sample.appName == "Slack")
        #expect(sample.pid == 99)
        #expect(sample.windowTitle == "general")
        #expect(sample.idleSeconds == 12.5)
        #expect(!sample.isIdle)
    }

    @Test func axFastPathEmitsAxTextEventWithoutScreenshot() throws {
        let fixture = try StoreFixture()
        var config = makeConfig()
        config.mode = .axOcr
        config.axEnabled = true
        let monitor = VisualCaptureMonitor(
            store: fixture.store,
            config: config,
            dataDirectory: fixture.directory,
            capturer: ClosureWindowCapturer { _ in nil },
            axExtractor: ClosureAccessibilityTextExtractor { _ in
                (title: "Product Chat", lines: ["Ship PR #5304 today"])
            },
            now: { 10_000 }
        )
        monitor.start()
        defer { monitor.stop() }

        monitor.handleFocusSample(sample("com.electron.lark", title: "Feishu"))
        #expect(TestSupport.waitUntil(timeout: 2.0) { (try? fixture.store.eventCount()) == 1 })
        let events = try fixture.store.recentEvents(limit: 5)
        #expect(events.first?.eventType == "ax_text")
        #expect(events.first?.textContent.contains("Ship PR #5304 today") == true)
        #expect(try fixture.store.mediaFrameCount() == 0)
    }

    @Test func vlmModeQueuesPendingVLMKeyframes() throws {
        let fixture = try StoreFixture()
        let image = try solidImage(gray: 0.4)
        var config = makeConfig()
        config.mode = .vlm
        config.vlmIntervalSec = 1.0
        config.vlmMaxWidth = 800
        let monitor = VisualCaptureMonitor(
            store: fixture.store,
            config: config,
            dataDirectory: fixture.directory,
            capturer: ClosureWindowCapturer { _ in image },
            axExtractor: ClosureAccessibilityTextExtractor { _ in nil },
            now: { 20_000 }
        )
        monitor.start()
        defer { monitor.stop() }

        monitor.handleFocusSample(sample("com.googlecode.iterm2", title: "agy — blade-agent"))
        #expect(TestSupport.waitUntil(timeout: 2.0) { (try? fixture.store.mediaFrameCount()) == 1 })
        let frames = try fixture.store.recentMediaFrames(limit: 5)
        #expect(frames.first?.ocrStatus == "pending_vlm")
        // OCRWorker only picks up 'pending', so pending_vlm stays untouched.
        #expect(try fixture.store.pendingMediaFrames(limit: 5).isEmpty)
    }

    @Test func hybridModeCapturesTerminalROIAndVLMKeyframes() throws {
        let fixture = try StoreFixture()
        let image = try solidImage(gray: 0.5)
        var config = makeConfig()
        config.mode = .hybrid
        config.vlmIntervalSec = 1.0
        let monitor = VisualCaptureMonitor(
            store: fixture.store,
            config: config,
            dataDirectory: fixture.directory,
            capturer: ClosureWindowCapturer { _ in image },
            axExtractor: ClosureAccessibilityTextExtractor { _ in nil },
            now: { 30_000 }
        )
        monitor.start()
        defer { monitor.stop() }

        monitor.handleFocusSample(sample("com.googlecode.iterm2", title: "tab-1"))
        #expect(TestSupport.waitUntil(timeout: 2.0) { (try? fixture.store.mediaFrameCount()) == 2 })
        let statuses = Set(try fixture.store.recentMediaFrames(limit: 5).map(\.ocrStatus))
        #expect(statuses == ["pending", "pending_vlm"])
    }
}