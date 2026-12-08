import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

/// Perceptual image hashing (64-bit dHash) and JPEG encoding.
public enum ImageHashing {
    /// Width/height of the grayscale thumbnail used by dHash.
    private static let sampleWidth = 9
    private static let sampleHeight = 8

    /// 64-bit difference hash: one bit per adjacent pixel pair in a 9x8
    /// grayscale downscale, row by row (MSB = first pair).
    public static func dHash64(of image: CGImage) -> UInt64 {
        var pixels = [UInt8](repeating: 0, count: sampleWidth * sampleHeight)
        guard let context = CGContext(
            data: &pixels,
            width: sampleWidth,
            height: sampleHeight,
            bitsPerComponent: 8,
            bytesPerRow: sampleWidth,
            space: CGColorSpaceCreateDeviceGray(),
            bitmapInfo: CGImageAlphaInfo.none.rawValue
        ) else {
            return 0
        }

        context.interpolationQuality = .high
        context.draw(image, in: CGRect(x: 0, y: 0, width: sampleWidth, height: sampleHeight))

        var hash: UInt64 = 0
        var bit: UInt64 = 1 << 63
        for row in 0..<sampleHeight {
            let offset = row * sampleWidth
            for column in 0..<(sampleWidth - 1) {
                if pixels[offset + column] > pixels[offset + column + 1] {
                    hash |= bit
                }
                bit >>= 1
            }
        }
        return hash
    }

    /// Number of differing bits between two hashes.
    public static func hammingDistance(_ lhs: UInt64, _ rhs: UInt64) -> Int {
        (lhs ^ rhs).nonzeroBitCount
    }

    /// Lowercase 16-character hexadecimal representation.
    public static func dHashHex(_ hash: UInt64) -> String {
        String(format: "%016llx", hash)
    }

    /// Encodes a `CGImage` as JPEG at `quality` (0...1).
    public static func encodeJPEG(image: CGImage, quality: Double) -> Data? {
        let clampedQuality = min(1, max(0, quality))
        let data = NSMutableData()
        guard let destination = CGImageDestinationCreateWithData(
            data,
            UTType.jpeg.identifier as CFString,
            1,
            nil
        ) else {
            return nil
        }
        let options: [CFString: Any] = [
            kCGImageDestinationLossyCompressionQuality: clampedQuality
        ]
        CGImageDestinationAddImage(destination, image, options as CFDictionary)
        guard CGImageDestinationFinalize(destination) else { return nil }
        return data as Data
    }
}