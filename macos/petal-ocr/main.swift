import AppKit
import Foundation
import Vision
import CoreML

// One-shot local OCR used by the independent petal prototype. No screen capture
// permissions, network, game commands, or LocWarp GPS helper changes.

func configureCPU(_ request: VNRecognizeTextRequest) throws {
    // One-shot OCR must not hang on ANE model compilation after a reboot.
    // Use the supported CPU path for every stage, including the numeric
    // fallback. Recognition level, language and confidence gates are unchanged.
    if #available(macOS 14.0, *) {
        guard let cpu = MLComputeDevice.allComputeDevices.first(where: {
            if case .cpu = $0 { return true }
            return false
        }) else {
            throw NSError(domain: "petal-ocr", code: 3,
                          userInfo: [NSLocalizedDescriptionKey: "CPU OCR unavailable"])
        }
        request.setComputeDevice(cpu, for: .main)
        request.setComputeDevice(cpu, for: .postProcessing)
    } else {
        request.usesCPUOnly = true
    }
}

struct NormalizedROI {
    let x: Double
    let y: Double
    let width: Double
    let height: Double

    init(arguments: ArraySlice<String>) throws {
        guard arguments.count == 4 else {
            throw NSError(domain: "petal-ocr", code: 2,
                          userInfo: [NSLocalizedDescriptionKey:
                            "ROI requires x y width height"])
        }
        let values = arguments.map { Double($0) }
        guard values.allSatisfy({ $0 != nil && $0!.isFinite }) else {
            throw NSError(domain: "petal-ocr", code: 2,
                          userInfo: [NSLocalizedDescriptionKey:
                            "ROI values must be finite numbers"])
        }
        let numbers = values.compactMap { $0 }
        self.x = numbers[0]
        self.y = numbers[1]
        self.width = numbers[2]
        self.height = numbers[3]
        guard x >= 0, y >= 0, width > 0, height > 0,
              x + width <= 1, y + height <= 1 else {
            throw NSError(domain: "petal-ocr", code: 2,
                          userInfo: [NSLocalizedDescriptionKey:
                            "ROI must be inside normalized image bounds"])
        }
    }
}

struct OCRRegion {
    let image: CGImage
    // Effective normalized top-left rectangle after pixel-boundary rounding.
    let x: Double
    let y: Double
    let width: Double
    let height: Double
}

func makeOCRRegion(image: CGImage, roi: NormalizedROI?) throws -> OCRRegion {
    guard let roi else {
        return OCRRegion(image: image, x: 0, y: 0, width: 1, height: 1)
    }

    let imageWidth = Double(image.width)
    let imageHeight = Double(image.height)
    let left = floor(roi.x * imageWidth)
    let top = floor(roi.y * imageHeight)
    let right = ceil((roi.x + roi.width) * imageWidth)
    let bottom = ceil((roi.y + roi.height) * imageHeight)
    let pixelWidth = right - left
    let pixelHeight = bottom - top
    guard pixelWidth >= 1, pixelHeight >= 1 else {
        throw NSError(domain: "petal-ocr", code: 2,
                      userInfo: [NSLocalizedDescriptionKey: "ROI is smaller than one pixel"])
    }

    // CGImage cropping addresses the decoded pixel buffer from its top-left
    // edge. Keep the public ROI convention and the Vision mapping top-left.
    let cropRect = CGRect(x: left, y: top,
                          width: pixelWidth, height: pixelHeight)
    guard let cropped = image.cropping(to: cropRect) else {
        throw NSError(domain: "petal-ocr", code: 2,
                      userInfo: [NSLocalizedDescriptionKey: "Unable to crop ROI"])
    }
    // Vision can omit an isolated single digit on a very small badge. Enlarge
    // the crop and add whitespace in memory; never turn missing OCR into zero.
    let scale = 3.0
    let padding = 20.0
    let canvasWidth = Int(pixelWidth * scale + padding * 2)
    let canvasHeight = Int(pixelHeight * scale + padding * 2)
    guard let context = CGContext(data: nil, width: canvasWidth, height: canvasHeight,
        bitsPerComponent: 8, bytesPerRow: 0, space: CGColorSpaceCreateDeviceRGB(),
        bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue) else {
        throw NSError(domain: "petal-ocr", code: 2)
    }
    context.setFillColor(CGColor(gray: 1, alpha: 1))
    context.fill(CGRect(x: 0, y: 0, width: canvasWidth, height: canvasHeight))
    context.interpolationQuality = .high
    context.draw(cropped, in: CGRect(x: padding, y: padding,
                                     width: pixelWidth * scale, height: pixelHeight * scale))
    guard let enlarged = context.makeImage() else { throw NSError(domain: "petal-ocr", code: 2) }
    return OCRRegion(image: enlarged,
                     x: (left - padding / scale) / imageWidth,
                     y: (top - padding / scale) / imageHeight,
                     width: (pixelWidth + 2 * padding / scale) / imageWidth,
                     height: (pixelHeight + 2 * padding / scale) / imageHeight)
}

func recognize(region: OCRRegion, sourceWidth: Int, sourceHeight: Int,
               allowFastFallback: Bool) throws -> [String: Any] {
    let started = CFAbsoluteTimeGetCurrent()
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["zh-Hant", "en-US", "ja-JP"]
    request.usesLanguageCorrection = false
    request.minimumTextHeight = 0.005
    try configureCPU(request)
    try VNImageRequestHandler(cgImage: region.image, orientation: .up).perform([request])
    var observations = request.results ?? []
    var method = "accurate"
    if observations.isEmpty && allowFastFallback {
        let fast = VNRecognizeTextRequest()
        fast.recognitionLevel = .fast
        fast.recognitionLanguages = ["en-US"]
        fast.usesLanguageCorrection = false
        fast.minimumTextHeight = 0.005
        try configureCPU(fast)
        try VNImageRequestHandler(cgImage: region.image, orientation: .up).perform([fast])
        observations = fast.results ?? []
        method = "fast_fallback"
    }
    let lines: [[String: Any]] = observations.compactMap { observation in
        guard let candidate = observation.topCandidates(1).first else { return nil }
        let box = observation.boundingBox
        // Vision uses a bottom-left normalized origin. Return the original
        // screenshot's normalized top-left coordinates, even for an ROI crop.
        return ["text": candidate.string, "confidence": candidate.confidence,
                "x": region.x + box.minX * region.width,
                "y": region.y + (1 - box.maxY) * region.height,
                "width": box.width * region.width,
                "height": box.height * region.height]
    }
    let elapsed = (CFAbsoluteTimeGetCurrent() - started) * 1000
    return ["width": sourceWidth, "height": sourceHeight,
            "roi_supported": true, "method": method, "compute": "cpu",
            "elapsed_ms": elapsed, "lines": lines]
}

do {
    let arguments = Array(CommandLine.arguments.dropFirst())
    guard !arguments.isEmpty else {
        throw NSError(domain: "petal-ocr", code: 1,
                      userInfo: [NSLocalizedDescriptionKey:
                        "Usage: petal-ocr screenshot.png [--roi x y width height] or --batch-roi ..."])
    }
    let imagePath = arguments[0]
    var rois: [NormalizedROI?] = [nil]
    var batch = false
    if arguments.count == 1 {
        rois = [nil]
    } else if arguments.count == 6 && arguments[1] == "--roi" {
        rois = [try NormalizedROI(arguments: arguments[2...5])]
    } else if arguments.count >= 6 && arguments[1] == "--batch-roi"
                && (arguments.count - 2) % 4 == 0 {
        batch = true
        rois = try stride(from: 2, to: arguments.count, by: 4).map { start in
            try NormalizedROI(arguments: arguments[start..<(start + 4)])
        }
    } else {
        throw NSError(domain: "petal-ocr", code: 1,
                      userInfo: [NSLocalizedDescriptionKey:
                        "Usage: petal-ocr screenshot.png [--roi x y width height] or --batch-roi ..."])
    }
    guard let image = NSImage(contentsOfFile: imagePath),
          let cg = image.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
        throw NSError(domain: "petal-ocr", code: 1,
                      userInfo: [NSLocalizedDescriptionKey: "Provide a readable screenshot path"])
    }
    let started = CFAbsoluteTimeGetCurrent()
    let results = try rois.map { roi in
        try recognize(region: makeOCRRegion(image: cg, roi: roi),
                      sourceWidth: cg.width, sourceHeight: cg.height,
                      allowFastFallback: roi != nil)
    }
    let result: [String: Any]
    if batch {
        result = ["width": cg.width, "height": cg.height, "roi_supported": true,
                  "compute": "cpu", "batch_elapsed_ms":
                    (CFAbsoluteTimeGetCurrent() - started) * 1000,
                  "batch": results]
    } else {
        result = results[0]
    }
    let data = try JSONSerialization.data(withJSONObject: result, options: [.sortedKeys])
    FileHandle.standardOutput.write(data)
    print("")
} catch {
    fputs("petal-ocr: \(error.localizedDescription)\n", stderr)
    exit(1)
}
