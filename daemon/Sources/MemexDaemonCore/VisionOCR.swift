import CoreGraphics
import Foundation
import Vision

/// Anything that can turn a window image into plain text.
public protocol OCRRecognizing: Sendable {
    func recognizeText(in image: CGImage) throws -> String
}

/// Apple Vision text recognition (`VNRecognizeTextRequest`, accurate mode).
public struct AppleVisionOCR: OCRRecognizing, Sendable {
    public init() {}

    public func recognizeText(in image: CGImage) throws -> String {
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.recognitionLanguages = ["zh-Hans", "en-US"]
        request.usesLanguageCorrection = true

        let handler = VNImageRequestHandler(cgImage: image, options: [:])
        try handler.perform([request])

        let observations = (request.results ?? []).sorted {
            $0.boundingBox.midY > $1.boundingBox.midY
        }
        return observations
            .compactMap { $0.topCandidates(1).first?.string }
            .joined(separator: "\n")
    }
}