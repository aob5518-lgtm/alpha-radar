import ExecutorCore
import Foundation
import ImageIO
import Vision

public struct ScreenEvidence: Sendable {
  public enum Stage: String, Sendable { case unknown, form, confirmation, result }

  public let stage: Stage
  public let market: Market?
  public let candleMinutes: Int?
  public let duration: Horizon?
  public let direction: Direction?
  public let premium: Decimal?
  public let displayedPayout: Decimal?
  public let totalPayout: Decimal?
  public let observedAt: Date

  public static func read(_ url: URL, at time: Date = .now) throws -> Self {
    let accessed = url.startAccessingSecurityScopedResource()
    defer { if accessed { url.stopAccessingSecurityScopedResource() } }
    let size = try url.resourceValues(forKeys: [.fileSizeKey]).fileSize ?? 0
    guard (1...12_000_000).contains(size),
      let source = CGImageSourceCreateWithURL(url as CFURL, nil),
      let image = CGImageSourceCreateThumbnailAtIndex(
        source, 0,
        [
          kCGImageSourceCreateThumbnailFromImageAlways: true,
          kCGImageSourceCreateThumbnailWithTransform: true,
          kCGImageSourceThumbnailMaxPixelSize: 2400,
        ] as CFDictionary)
    else { throw DeviceError.unsupportedScreen }
    let request = VNRecognizeTextRequest()
    request.recognitionLanguages = ["zh-Hans", "en-US"]
    request.recognitionLevel = .accurate
    try VNImageRequestHandler(cgImage: image).perform([request])
    let lines = (request.results ?? []).compactMap { observation in
      observation.topCandidates(1).first.flatMap { $0.confidence >= 0.8 ? $0.string : nil }
    }
    return parse(lines: lines, at: time)
  }

  package static func parse(lines: [String], at time: Date) -> Self {
    let values = lines.map {
      $0.uppercased().replacingOccurrences(of: "：", with: ":")
        .trimmingCharacters(in: .whitespacesAndNewlines)
    }
    func unique<T: Hashable>(_ matches: [T]) -> T? {
      let candidates = Set(matches)
      return candidates.count == 1 ? candidates.first : nil
    }
    let stage: Stage
    if values.contains(where: { ["ORDER RESULT", "订单结果"].contains($0) }) {
      stage = .result
    } else if values.contains(where: { ["ORDER CONFIRMATION", "确认订单", "订单确认"].contains($0) }) {
      stage = .confirmation
    } else if values.contains(where: { ["EVENT CONTRACTS", "事件合约"].contains($0) }) {
      stage = .form
    } else {
      stage = .unknown
    }
    let market = unique(
      values.compactMap { value -> Market? in
        let tag = value.wholeMatch(of: /(?:(?:MARKET|市场|交易对):\s*)?(BTCUSDT|ETHUSDT)/)
        return tag.flatMap { Market(rawValue: String($0.1)) }
      })
    let duration = unique(
      values.compactMap { value -> Horizon? in
        let match = value.wholeMatch(
          of: /(?:时间单位|合约时长|CONTRACT DURATION)\s*:?\s*(10|30)\s*(?:分钟|MIN|M)/)
        return match.flatMap { Int($0.1) }.flatMap(Horizon.init(rawValue:))
      })
    let candle = unique(
      values.compactMap { value -> Int? in
        let match = value.wholeMatch(of: /(?:K线周期|CANDLE INTERVAL):\s*([1-9][0-9]?)\s*(?:分钟|MIN|M)/)
        return match.flatMap { Int($0.1) }
      })
    let percent = unique(
      values.compactMap { value -> Decimal? in
        let match = value.wholeMatch(
          of: /(?:收益率|支付率|PAYOUT RATE)\s*:?\s*(\d{1,3}(?:\.\d{1,3})?)\s*%/)
        return match.flatMap {
          Decimal(string: String($0.1), locale: Locale(identifier: "en_US_POSIX"))
        }
      })
    let direction = unique(
      values.compactMap { value -> Direction? in
        let match = value.wholeMatch(of: /(?:DIRECTION|方向):\s*(HIGHER|LOWER)/)
        return match.flatMap { Direction(rawValue: $0.1.lowercased()) }
      })
    let premium = unique(
      values.compactMap { value -> Decimal? in
        let match = value.wholeMatch(of: /(?:PREMIUM|权利金):\s*(\d{1,10}(?:\.\d{1,8})?)\s*USDT/)
        return match.flatMap {
          Decimal(string: String($0.1), locale: Locale(identifier: "en_US_POSIX"))
        }
      })
    let multiple = unique(
      values.compactMap { value -> Decimal? in
        let match = value.wholeMatch(
          of: /(?:TOTAL PAYOUT MULTIPLIER|总支付倍数):\s*(\d{1,3}(?:\.\d{1,4})?)\s*[X×]/)
        return match.flatMap {
          Decimal(string: String($0.1), locale: Locale(identifier: "en_US_POSIX"))
        }
      })
    return .init(
      stage: stage, market: market, candleMinutes: candle, duration: duration,
      direction: stage == .confirmation ? direction : nil,
      premium: stage == .confirmation ? premium : nil, displayedPayout: percent,
      totalPayout: stage == .confirmation ? multiple : nil, observedAt: time)
  }
}
