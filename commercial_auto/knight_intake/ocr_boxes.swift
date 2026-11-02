// Local macOS Vision OCR with bounding boxes. Pages never leave this machine.
// Usage: ocr_boxes image.png [image.png ...]  ->  JSON [{page, confidence, lines:[{text, confidence, x, y, w, h}]}]
// "page" is the 1-based position of the image argument; callers render / clean pages first.
// Coordinates are normalized, origin top-left, so callers can group table rows by y.
import Foundation
import Vision
import AppKit

struct Line: Codable { let text: String; let confidence: Float; let x: Double; let y: Double; let w: Double; let h: Double }
struct Page: Codable { let page: Int; let confidence: Float; let lines: [Line] }

let args = CommandLine.arguments
guard args.count >= 2 else { fputs("Usage: ocr_boxes image.png [image.png ...]\n", stderr); exit(2) }
var output: [Page] = []
for (index, path) in args.dropFirst().enumerated() {
    let number = index + 1
    guard let image = NSImage(contentsOfFile: path) else { fputs("Cannot open \(path)\n", stderr); exit(1) }
    var rect = NSRect(origin: .zero, size: image.size)
    guard let cg = image.cgImage(forProposedRect: &rect, context: nil, hints: nil) else { exit(1) }
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["en-US"]
    request.usesLanguageCorrection = false
    do { try VNImageRequestHandler(cgImage: cg, options: [:]).perform([request]) }
    catch { fputs("OCR failed on page \(number): \(error)\n", stderr); exit(1) }
    var lines: [Line] = []
    for result in request.results ?? [] {
        guard let top = result.topCandidates(1).first else { continue }
        let b = result.boundingBox
        lines.append(Line(text: top.string, confidence: top.confidence, x: b.minX, y: 1 - b.maxY, w: b.width, h: b.height))
    }
    let mean = lines.isEmpty ? 0 : lines.map { $0.confidence }.reduce(0, +) / Float(lines.count)
    output.append(Page(page: number, confidence: mean, lines: lines))
}
let encoder = JSONEncoder()
encoder.outputFormatting = [.sortedKeys]
FileHandle.standardOutput.write(try encoder.encode(output))
