import CoreGraphics
import CoreText
import Foundation
import ImageIO
import Testing

@testable import MemexDaemonCore

@Suite struct OCRWorkerTests {
    // MARK: - Fixtures

    private struct StubRecognizer: OCRRecognizing {
        let text: String

        init(_ text: String) {
            self.text = text
        }

        func recognizeText(in image: CGImage) throws -> String {
            text
        }
    }

    private struct GatingOutcome {
        let processed: Int
        let frame: StoredMediaFrame?
        let eventCount: Int
        let fileExists: Bool
        let dateDirectoryExists: Bool
    }

    private func makeConfig(
        deleteAfterOCR: Bool = true,
        batchSize: Int = 4,
        ocrAlways: Bool = false,
        idleThreshold: TimeInterval = 60
    ) -> VisualCaptureConfig {
        var config = VisualCaptureConfig.default
        config.deleteAfterOCR = deleteAfterOCR
        config.ocrBatchSize = batchSize
        config.ocrAlways = ocrAlways
        config.ocrIdleThresholdSec = idleThreshold
        config.ocrPollIntervalSec = 0.5
        return config
    }

    private func solidImage(
        width: Int = 160,
        height: Int = 100,
        gray: CGFloat = 0.5
    ) throws -> CGImage {
        guard let context = CGContext(
            data: nil,
            width: width,
            height: height,
            bitsPerComponent: 8,
            bytesPerRow: 0,
            space: CGColorSpaceCreateDeviceRGB(),
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else {
            throw TestSupport.TestError.unexpectedResponse("could not create CGContext")
        }
        context.setFillColor(CGColor(red: gray, green: gray, blue: gray, alpha: 1))
        context.fill(CGRect(x: 0, y: 0, width: width, height: height))
        guard let image = context.makeImage() else {
            throw TestSupport.TestError.unexpectedResponse("could not render CGImage")
        }
        return image
    }

    private func dayDirectory(for ts: Int64, in root: URL) -> URL {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = TimeZone.current
        formatter.dateFormat = "yyyy-MM-dd"
        let day = formatter.string(from: Date(timeIntervalSince1970: Double(ts) / 1000.0))
        return root
            .appendingPathComponent("media", isDirectory: true)
            .appendingPathComponent(day, isDirectory: true)
    }

    @discardableResult
    private func insertFrame(
        fixture: StoreFixture,
        ts: Int64,
        app: String = "com.electron.lark",
        windowTitle: String = "产品讨论",
        sequence: Int = 1
    ) throws -> (id: Int64, filePath: String, directory: URL) {
        let directory = dayDirectory(for: ts, in: fixture.directory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let url = directory.appendingPathComponent("\(ts)_\(sequence).jpg")
        let jpeg = try #require(ImageHashing.encodeJPEG(image: try solidImage(), quality: 0.8))
        try jpeg.write(to: url)

        let id = try fixture.store.insertMediaFrame(
            MediaFrameRecord(
                ts: ts,
                app: app,
                windowTitle: windowTitle,
                phash: "phash",
                filePath: url.path
            )
        )
        return (id, url.path, directory)
    }

    private func makeWorker(
        fixture: StoreFixture,
        config: VisualCaptureConfig,
        text: String,
        ac: Bool,
        idle: TimeInterval
    ) -> OCRWorker {
        OCRWorker(
            store: fixture.store,
            config: config,
            dataDirectory: fixture.directory,
            recognizer: StubRecognizer(text),
            powerProbe: PowerAndIdleProbe(
                isOnACPower: { ac },
                idleSeconds: { idle }
            )
        )
    }

    private func execute(
        ac: Bool,
        idle: TimeInterval,
        force: Bool,
        text: String = "Alice: hello\nBob: hi",
        deleteAfterOCR: Bool = true,
        batchSize: Int = 4,
        ocrAlways: Bool = false
    ) throws -> GatingOutcome {
        let fixture = try StoreFixture()
        let config = makeConfig(
            deleteAfterOCR: deleteAfterOCR,
            batchSize: batchSize,
            ocrAlways: ocrAlways
        )
        let inserted = try insertFrame(fixture: fixture, ts: 1_700_000_000_000)
        let worker = makeWorker(
            fixture: fixture,
            config: config,
            text: text,
            ac: ac,
            idle: idle
        )

        let processed = worker.processPendingOnce(force: force)
        let frame = try fixture.store.mediaFrame(id: inserted.id)
        let eventCount = try fixture.store.eventCount()

        return GatingOutcome(
            processed: processed,
            frame: frame,
            eventCount: eventCount,
            fileExists: FileManager.default.fileExists(atPath: inserted.filePath),
            dateDirectoryExists: FileManager.default.fileExists(atPath: inserted.directory.path)
        )
    }

    // MARK: - Power / idle gating

    @Test func batteryAndActiveSkipsOCR() throws {
        let outcome = try execute(ac: false, idle: 1.0, force: false)

        #expect(outcome.processed == 0)
        #expect(outcome.frame?.ocrStatus == "pending")
        #expect(outcome.eventCount == 0)
        #expect(outcome.fileExists)
        #expect(outcome.dateDirectoryExists)
    }

    @Test func batteryAndIdleRunsOCR() throws {
        let outcome = try execute(ac: false, idle: 120.0, force: false)

        #expect(outcome.processed == 1)
        #expect(outcome.frame?.ocrStatus == "done")
        #expect(outcome.eventCount == 1)
        #expect(!outcome.fileExists)
    }

    @Test func acPowerAndActiveRunsOCR() throws {
        let outcome = try execute(ac: true, idle: 0.5, force: false)

        #expect(outcome.processed == 1)
        #expect(outcome.frame?.ocrStatus == "done")
        #expect(outcome.eventCount == 1)
    }

    @Test func forceRunsOnBatteryWhileActive() throws {
        let outcome = try execute(ac: false, idle: 0.5, force: true)

        #expect(outcome.processed == 1)
        #expect(outcome.frame?.ocrStatus == "done")
        #expect(outcome.eventCount == 1)
    }

    @Test func ocrAlwaysRunsOnBatteryWhileActive() throws {
        let outcome = try execute(ac: false, idle: 0.5, force: false, ocrAlways: true)

        #expect(outcome.processed == 1)
        #expect(outcome.frame?.ocrStatus == "done")
    }

    @Test func idleThresholdBoundaryIsInclusive() throws {
        let outcome = try execute(ac: false, idle: 60.0, force: false)
        #expect(outcome.processed == 1)
    }

    // MARK: - Deletion / expiry

    @Test func deletesImageAndMarksExpiredWhenConfigured() throws {
        let outcome = try execute(ac: true, idle: 0, force: false, deleteAfterOCR: true)

        #expect(outcome.processed == 1)
        #expect(!outcome.fileExists)
        #expect(!outcome.dateDirectoryExists)
        #expect(outcome.frame?.expired == true)
        #expect(outcome.frame?.ocrStatus == "done")
    }

    @Test func keepsImageWhenDeleteAfterOCRIsFalse() throws {
        let outcome = try execute(ac: true, idle: 0, force: false, deleteAfterOCR: false)

        #expect(outcome.processed == 1)
        #expect(outcome.fileExists)
        #expect(outcome.frame?.expired == false)
    }

    // MARK: - Events

    @Test func createsSearchableScreenOCREventWithPayload() throws {
        let fixture = try StoreFixture()
        let config = makeConfig(deleteAfterOCR: false)
        let inserted = try insertFrame(
            fixture: fixture,
            ts: 1_700_000_123_456,
            app: "com.alibaba.DingTalkMac",
            windowTitle: "研发群"
        )
        let worker = makeWorker(
            fixture: fixture,
            config: config,
            text: "Alice: 明天发布 beta 版本",
            ac: true,
            idle: 0
        )

        #expect(worker.processPendingOnce() == 1)

        let events = try fixture.store.recentEvents(limit: 10)
        #expect(events.count == 1)
        let event = try #require(events.first)
        #expect(event.ts == 1_700_000_123_456)
        #expect(event.source == "im")
        #expect(event.eventType == "screen_ocr")
        #expect(event.app == "com.alibaba.DingTalkMac")
        #expect(event.contextKey == "研发群")
        #expect(event.textContent == "Alice: 明天发布 beta 版本")

        let payload = try TestSupport.jsonObject(Data(event.payloadJSON.utf8))
        #expect(payload["app_alias"] as? String == "dingtalk")
        #expect(payload["frame_id"] as? Int == Int(inserted.id))
        #expect(payload["window_title"] as? String == "研发群")
        #expect(payload["char_count"] as? Int == event.textContent.count)

        #expect(try fixture.store.searchEvents(matching: "beta").count == 1)
        #expect(try fixture.store.mediaFrame(id: inserted.id)?.ocrText == event.textContent)
    }

    @Test func emptyOCRTextCompletesFrameWithoutEvent() throws {
        let fixture = try StoreFixture()
        let config = makeConfig(deleteAfterOCR: true)
        let inserted = try insertFrame(fixture: fixture, ts: 1_700_000_000_001)
        let worker = makeWorker(
            fixture: fixture,
            config: config,
            text: "\n   \n— —\n",
            ac: true,
            idle: 0
        )

        #expect(worker.processPendingOnce() == 1)
        #expect(try fixture.store.eventCount() == 0)
        let frame = try #require(try fixture.store.mediaFrame(id: inserted.id))
        #expect(frame.ocrStatus == "done")
        #expect(frame.ocrText.isEmpty)
        #expect(frame.expired)
        #expect(!FileManager.default.fileExists(atPath: inserted.filePath))
    }

    @Test func deduplicatesRepeatedWindowTextAcrossFrames() throws {
        let fixture = try StoreFixture()
        let config = makeConfig(deleteAfterOCR: false, batchSize: 4)
        let first = try insertFrame(fixture: fixture, ts: 1_700_000_000_000, sequence: 1)
        let second = try insertFrame(fixture: fixture, ts: 1_700_000_006_000, sequence: 2)
        let worker = makeWorker(
            fixture: fixture,
            config: config,
            text: "Alice: deploy is green\nBob: nice work",
            ac: true,
            idle: 0
        )

        #expect(worker.processPendingOnce() == 2)

        #expect(try fixture.store.eventCount() == 1)
        let storedEvents = try fixture.store.recentEvents(limit: 10)
        #expect(storedEvents.first?.textContent == "Alice: deploy is green\nBob: nice work")

        let firstFrame = try #require(try fixture.store.mediaFrame(id: first.id))
        let secondFrame = try #require(try fixture.store.mediaFrame(id: second.id))
        #expect(firstFrame.ocrText == "Alice: deploy is green\nBob: nice work")
        #expect(secondFrame.ocrText.isEmpty)
        #expect(secondFrame.ocrStatus == "done")
    }

    @Test func batchSizeLimitsFramesPerRun() throws {
        let fixture = try StoreFixture()
        let config = makeConfig(deleteAfterOCR: false, batchSize: 2)
        for index in 0..<3 {
            _ = try insertFrame(
                fixture: fixture,
                ts: 1_700_000_000_000 + Int64(index * 1_000),
                sequence: index + 1
            )
        }
        let worker = makeWorker(
            fixture: fixture,
            config: config,
            text: "message \(UUID().uuidString)",
            ac: true,
            idle: 0
        )

        #expect(worker.processPendingOnce() == 2)
        #expect(try fixture.store.pendingMediaFrames(limit: 10).count == 1)
        #expect(worker.processPendingOnce() == 1)
        #expect(try fixture.store.pendingMediaFrames(limit: 10).isEmpty)
    }

    @Test func missingImageMarksFrameFailed() throws {
        let fixture = try StoreFixture()
        let config = makeConfig(deleteAfterOCR: true)
        let id = try fixture.store.insertMediaFrame(
            MediaFrameRecord(ts: 1_700_000_000_000, app: "com.electron.lark", filePath: "/tmp/does-not-exist.jpg")
        )
        let worker = makeWorker(fixture: fixture, config: config, text: "hello", ac: true, idle: 0)

        #expect(worker.processPendingOnce() == 0)
        let frame = try #require(try fixture.store.mediaFrame(id: id))
        #expect(frame.ocrStatus == "failed")
        #expect(try fixture.store.eventCount() == 0)
    }

    // MARK: - Apple Vision

    private func renderTextImage(_ text: String) throws -> CGImage {
        let width = 900
        let height = 220
        guard let context = CGContext(
            data: nil,
            width: width,
            height: height,
            bitsPerComponent: 8,
            bytesPerRow: 0,
            space: CGColorSpaceCreateDeviceRGB(),
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else {
            throw TestSupport.TestError.unexpectedResponse("could not create CGContext")
        }

        context.setFillColor(CGColor(red: 1, green: 1, blue: 1, alpha: 1))
        context.fill(CGRect(x: 0, y: 0, width: width, height: height))

        let font = CTFontCreateWithName("Helvetica-Bold" as CFString, 80, nil)
        let attributes: [CFString: Any] = [
            kCTFontAttributeName: font,
            kCTForegroundColorAttributeName: CGColor(red: 0, green: 0, blue: 0, alpha: 1)
        ]
        guard let attributed = CFAttributedStringCreate(
            nil,
            text as CFString,
            attributes as CFDictionary
        ) else {
            throw TestSupport.TestError.unexpectedResponse("could not create attributed string")
        }
        let line = CTLineCreateWithAttributedString(attributed)
        context.textPosition = CGPoint(x: 40, y: 70)
        CTLineDraw(line, context)

        guard let image = context.makeImage() else {
            throw TestSupport.TestError.unexpectedResponse("could not render text image")
        }
        return image
    }

    @Test func appleVisionRecognizesRenderedText() throws {
        let image = try renderTextImage("MEMEX OCR 12345")
        let text = try AppleVisionOCR().recognizeText(in: image)

        let uppercased = text.uppercased()
        #expect(!text.isEmpty)
        #expect(uppercased.contains("MEMEX"))
        #expect(text.contains("12345"))
    }
}