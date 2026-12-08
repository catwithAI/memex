import CoreGraphics
import Foundation
import ImageIO
import Testing

@testable import MemexDaemonCore

@Suite struct ImageHashingTests {
    private enum ImageError: Error {
        case couldNotCreateContext
        case couldNotCreateImage
        case couldNotDecode
    }

    private func makeImage(
        width: Int = 120,
        height: Int = 80,
        draw: (CGContext) -> Void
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
            throw ImageError.couldNotCreateContext
        }

        context.setFillColor(CGColor(red: 1, green: 1, blue: 1, alpha: 1))
        context.fill(CGRect(x: 0, y: 0, width: width, height: height))
        draw(context)
        guard let image = context.makeImage() else {
            throw ImageError.couldNotCreateImage
        }
        return image
    }

    private func verticalHalves(left: CGFloat = 1, right: CGFloat = 0) throws -> CGImage {
        try makeImage { context in
            let width = 120.0
            let height = 80.0
            context.setFillColor(CGColor(red: left, green: left, blue: left, alpha: 1))
            context.fill(CGRect(x: 0, y: 0, width: width / 2, height: height))
            context.setFillColor(CGColor(red: right, green: right, blue: right, alpha: 1))
            context.fill(CGRect(x: width / 2, y: 0, width: width / 2, height: height))
        }
    }

    private func horizontalStripes() throws -> CGImage {
        try makeImage { context in
            for row in 0..<20 {
                let value: CGFloat = row.isMultiple(of: 2) ? 0 : 1
                context.setFillColor(CGColor(red: value, green: value, blue: value, alpha: 1))
                context.fill(CGRect(x: 0, y: CGFloat(row) * 4, width: 120, height: 4))
            }
        }
    }

    private func decode(_ data: Data) throws -> CGImage {
        guard let source = CGImageSourceCreateWithData(data as CFData, nil),
              let image = CGImageSourceCreateImageAtIndex(source, 0, nil)
        else {
            throw ImageError.couldNotDecode
        }
        return image
    }

    @Test func identicalImagesHaveZeroDistance() throws {
        let image = try verticalHalves()
        let first = ImageHashing.dHash64(of: image)
        let second = ImageHashing.dHash64(of: image)

        #expect(first == second)
        #expect(ImageHashing.hammingDistance(first, second) == 0)
    }

    @Test func similarImagesStayBelowThreshold() throws {
        let blackOnWhite = try verticalHalves(right: 0)
        let blackOnGray = try verticalHalves(right: 0.4)

        let distance = ImageHashing.hammingDistance(
            ImageHashing.dHash64(of: blackOnWhite),
            ImageHashing.dHash64(of: blackOnGray)
        )
        #expect(distance <= 4)
    }

    @Test func differentLayoutsHaveLargeDistance() throws {
        let vertical = try verticalHalves()
        let stripes = try horizontalStripes()

        let distance = ImageHashing.hammingDistance(
            ImageHashing.dHash64(of: vertical),
            ImageHashing.dHash64(of: stripes)
        )
        #expect(distance > 8)
    }

    @Test func hammingDistanceCountsBits() {
        #expect(ImageHashing.hammingDistance(0, 0) == 0)
        #expect(ImageHashing.hammingDistance(0, 1) == 1)
        #expect(ImageHashing.hammingDistance(0, .max) == 64)
        #expect(ImageHashing.hammingDistance(0b1010, 0b0011) == 2)
        #expect(ImageHashing.hammingDistance(0b1010, 0b0011) == ImageHashing.hammingDistance(0b0011, 0b1010))
    }

    @Test func hexFormattingIsStable() throws {
        #expect(ImageHashing.dHashHex(0) == "0000000000000000")
        #expect(ImageHashing.dHashHex(.max) == "ffffffffffffffff")

        let hash = ImageHashing.dHash64(of: try verticalHalves())
        let hex = ImageHashing.dHashHex(hash)
        let allHexDigits = hex.allSatisfy { $0.isHexDigit }
        #expect(hex.count == 16)
        #expect(allHexDigits)
    }

    @Test func jpegEncodingProducesDecodableImage() throws {
        let image = try verticalHalves()
        let originalHash = ImageHashing.dHash64(of: image)

        let highQuality = try #require(ImageHashing.encodeJPEG(image: image, quality: 0.9))
        let lowQuality = try #require(ImageHashing.encodeJPEG(image: image, quality: 0.2))

        #expect(!highQuality.isEmpty)
        #expect(highQuality.starts(with: [0xFF, 0xD8]))
        #expect(!lowQuality.isEmpty)
        #expect(highQuality.count >= lowQuality.count)

        let decodedHash = ImageHashing.dHash64(of: try decode(highQuality))
        #expect(ImageHashing.hammingDistance(originalHash, decodedHash) <= 4)
    }
}