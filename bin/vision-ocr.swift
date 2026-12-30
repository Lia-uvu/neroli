import Foundation
import Vision
import ImageIO
import Dispatch

let args = Array(CommandLine.arguments.dropFirst())
if args.isEmpty {
    FileHandle.standardOutput.write(Data("[]".utf8))
    exit(0)
}

func recognizeText(at path: String) -> String {
    let url = URL(fileURLWithPath: path)
    guard let src = CGImageSourceCreateWithURL(url as CFURL, nil),
          let cgImage = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
        return ""
    }
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["zh-Hans", "en-US"]
    request.usesLanguageCorrection = true
    let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
    do {
        try handler.perform([request])
        let lines = (request.results ?? []).compactMap { $0.topCandidates(1).first?.string }
        return lines.joined(separator: "\n")
    } catch {
        return ""
    }
}

var results = Array<[String: String]>(repeating: ["path": "", "text": ""], count: args.count)

if args.count == 1 {
    let path = args[0]
    results[0] = ["path": path, "text": recognizeText(at: path)]
} else {
    let lock = NSLock()
    DispatchQueue.concurrentPerform(iterations: args.count) { idx in
        let path = args[idx]
        let text = recognizeText(at: path)
        lock.lock()
        results[idx] = ["path": path, "text": text]
        lock.unlock()
    }
}

do {
    let data = try JSONSerialization.data(withJSONObject: results, options: [])
    FileHandle.standardOutput.write(data)
} catch {
    FileHandle.standardOutput.write(Data("[]".utf8))
}
