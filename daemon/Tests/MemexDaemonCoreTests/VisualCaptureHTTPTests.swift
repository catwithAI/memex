import CoreGraphics
import Foundation
import Testing

@testable import MemexDaemonCore

@Suite struct VisualCaptureHTTPTests {
    private struct StubRecognizer: OCRRecognizing {
        let text: String

        func recognizeText(in image: CGImage) throws -> String {
            text
        }
    }

    private func makeRouter(
        fixture: BufferFixture,
        config: VisualCaptureConfig,
        worker: OCRWorker?
    ) -> HTTPRouter {
        let clock: @Sendable () -> Date = { Date(timeIntervalSince1970: 1_012) }
        return HTTPRouter(
            buffer: fixture.buffer,
            pid: 9001,
            startedAt: Date(timeIntervalSince1970: 1_000),
            now: clock,
            store: fixture.store,
            visualCapture: config,
            ocrWorker: worker
        )
    }

    private func makeConfig(deleteAfterOCR: Bool = false) -> VisualCaptureConfig {
        var config = VisualCaptureConfig.default
        config.deleteAfterOCR = deleteAfterOCR
        config.ocrPollIntervalSec = 0.5
        return config
    }

    private func insertFrame(fixture: BufferFixture, ts: Int64 = 1_700_000_000_000) throws -> Int64 {
        let directory = fixture.directory
            .appendingPathComponent("media", isDirectory: true)
            .appendingPathComponent("2023-11-14", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)

        guard let context = CGContext(
            data: nil,
            width: 120,
            height: 80,
            bitsPerComponent: 8,
            bytesPerRow: 0,
            space: CGColorSpaceCreateDeviceRGB(),
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ), let image = context.makeImage(),
           let jpeg = ImageHashing.encodeJPEG(image: image, quality: 0.8)
        else {
            throw TestSupport.TestError.unexpectedResponse("could not render test frame")
        }

        let url = directory.appendingPathComponent("\(ts)_001.jpg")
        try jpeg.write(to: url)

        return try fixture.store.insertMediaFrame(
            MediaFrameRecord(
                ts: ts,
                app: "com.electron.lark",
                windowTitle: "产品讨论",
                phash: "abc",
                filePath: url.path
            )
        )
    }

    @Test func flushEndpointRunsOCRAndReturnsProcessedCount() throws {
        let fixture = try BufferFixture()
        let config = makeConfig()
        let frameID = try insertFrame(fixture: fixture)
        let worker = OCRWorker(
            store: fixture.store,
            config: config,
            dataDirectory: fixture.directory,
            recognizer: StubRecognizer(text: "Alice: hello from Feishu"),
            powerProbe: PowerAndIdleProbe(isOnACPower: { false }, idleSeconds: { 0 })
        )
        let router = makeRouter(fixture: fixture, config: config, worker: worker)

        let response = router.handle(HTTPRequest(method: "POST", path: "/v1/ocr/flush"))

        #expect(response.status == 200)
        #expect(response.headers["Access-Control-Allow-Origin"] == "*")
        let body = try TestSupport.jsonBody(of: response)
        #expect(body["processed"] as? Int == 1)

        let frame = try #require(try fixture.store.mediaFrame(id: frameID))
        #expect(frame.ocrStatus == "done")
        #expect(try fixture.store.eventCount() == 1)

        // A second flush has nothing pending.
        let second = router.handle(HTTPRequest(method: "POST", path: "/v1/ocr/flush"))
        #expect(second.status == 200)
        #expect(try TestSupport.jsonBody(of: second)["processed"] as? Int == 0)
    }

    @Test func flushEndpointReturns503WhenVisualCaptureDisabled() throws {
        let fixture = try BufferFixture()
        let router = makeRouter(fixture: fixture, config: makeConfig(), worker: nil)

        let response = router.handle(HTTPRequest(method: "POST", path: "/v1/ocr/flush"))

        #expect(response.status == 503)
        let body = try TestSupport.jsonBody(of: response)
        #expect((body["error"] as? String)?.contains("disabled") == true)
    }

    @Test func flushEndpointRejectsGetAndAllowsPreflight() throws {
        let fixture = try BufferFixture()
        let router = makeRouter(fixture: fixture, config: makeConfig(), worker: nil)

        let get = router.handle(HTTPRequest(method: "GET", path: "/v1/ocr/flush"))
        #expect(get.status == 405)
        #expect(get.headers["Allow"] == "POST, OPTIONS")

        let options = router.handle(HTTPRequest(method: "OPTIONS", path: "/v1/ocr/flush"))
        #expect(options.status == 204)
    }

    @Test func healthReportsMediaFrameStatsAndVisualCaptureStatus() throws {
        let fixture = try BufferFixture()
        let config = makeConfig()
        let frameID = try insertFrame(fixture: fixture)
        let worker = OCRWorker(
            store: fixture.store,
            config: config,
            dataDirectory: fixture.directory,
            recognizer: StubRecognizer(text: "quarterly planning"),
            powerProbe: PowerAndIdleProbe(isOnACPower: { false }, idleSeconds: { 0 })
        )
        let router = makeRouter(fixture: fixture, config: config, worker: worker)

        let before = try TestSupport.jsonBody(
            of: router.handle(HTTPRequest(method: "GET", path: "/health"))
        )
        let beforeStats = try #require(before["media_frames"] as? [String: Any])
        #expect(beforeStats["total"] as? Int == 1)
        #expect(beforeStats["pending"] as? Int == 1)
        #expect(beforeStats["done"] as? Int == 0)

        let visual = try #require(before["visual_capture"] as? [String: Any])
        #expect(visual["enabled"] as? Bool == true)
        #expect(visual["target_apps"] as? [String] == ["dingtalk", "feishu", "slack", "terminal"])
        #expect(visual["ocr_always"] as? Bool == false)

        #expect(router.handle(HTTPRequest(method: "POST", path: "/v1/ocr/flush")).status == 200)

        let after = try TestSupport.jsonBody(
            of: router.handle(HTTPRequest(method: "GET", path: "/health"))
        )
        let afterStats = try #require(after["media_frames"] as? [String: Any])
        #expect(afterStats["total"] as? Int == 1)
        #expect(afterStats["pending"] as? Int == 0)
        #expect(afterStats["done"] as? Int == 1)
        #expect(try fixture.store.mediaFrame(id: frameID)?.ocrStatus == "done")
    }

    @Test func healthWithoutVisualWiringStillReportsCoreFields() throws {
        let fixture = try BufferFixture()
        let router = HTTPRouter(
            buffer: fixture.buffer,
            pid: 7,
            startedAt: Date(timeIntervalSince1970: 0),
            now: { Date(timeIntervalSince1970: 10) }
        )

        let body = try TestSupport.jsonBody(
            of: router.handle(HTTPRequest(method: "GET", path: "/health"))
        )
        #expect(body["status"] as? String == "ok")
        #expect(body["pid"] as? Int == 7)
        #expect(body["media_frames"] == nil)
        #expect(body["visual_capture"] == nil)
    }
}