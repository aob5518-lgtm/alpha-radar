import ExecutorCore
import Foundation
import ImageIO
import Vision

package struct OrderEvidenceImport: Equatable, Sendable {
  let id = UUID()
  let intent: Intent

  package init(intent: Intent) { self.intent = intent }

  package func matches(
    _ review: ActiveProductionReview?, at instant: ContinuousClock.Instant, now: Date
  )
    -> Bool
  {
    guard let review, review.intent == intent else { return false }
    return review.secondsRemaining(at: instant, now: now) > 0
  }
}

public struct ScreenEvidence: Sendable {
  public enum Stage: String, Sendable { case unknown, form, confirmation, result }

  package enum Field: String, CaseIterable { case market, duration, direction, premium, payout }
  package enum Check { case matches, missing, differs, belowMinimum }

  public let stage: Stage
  public let market: Market?
  public let candleMinutes: Int?
  public let duration: Horizon?
  public let direction: Direction?
  public let premium: Decimal?
  public let displayedPayout: Decimal?
  public let totalPayout: Decimal?
  public let observedAt: Date
  private let conflictingHeadings: Bool

  package func check(_ field: Field, against intent: Intent) -> Check {
    guard stage == .confirmation else { return .missing }
    func compare<T: Equatable>(_ observed: T?, _ expected: T?) -> Check {
      guard let observed, let expected else { return .missing }
      return observed == expected ? .matches : .differs
    }
    let locale = Locale(identifier: "en_US_POSIX")
    switch field {
    case .market: return compare(market, intent.symbol)
    case .duration: return compare(duration, intent.horizonMinutes)
    case .direction: return compare(direction, intent.direction)
    case .premium: return compare(premium, Decimal(string: intent.suggestedStake, locale: locale))
    case .payout:
      guard let totalPayout, let minimum = Decimal(string: intent.minimumPayout, locale: locale)
      else { return .missing }
      return totalPayout >= minimum ? .matches : .belowMinimum
    }
  }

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
    func recognize(languages: [String]) throws -> Self {
      let request = VNRecognizeTextRequest()
      request.recognitionLanguages = languages
      request.recognitionLevel = .accurate
      try VNImageRequestHandler(cgImage: image).perform([request])
      let lines = (request.results ?? []).compactMap { observation in
        observation.topCandidates(1).first.flatMap { $0.confidence >= 0.8 ? $0.string : nil }
      }
      return parse(lines: lines, at: time)
    }
    let primary = try recognize(languages: ["zh-Hans", "en-US"])
    guard primary.stage == .unknown, !primary.conflictingHeadings else { return primary }
    // Vision confidence is sensitive to language order. Parse each pass independently.
    let english = try recognize(languages: ["en-US", "zh-Hans"])
    return english.stage == .unknown ? primary : english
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
    let confirmationHeading = values.contains {
      ["ORDER CONFIRMATION", "确认订单", "订单确认"].contains($0)
    }
    let resultHeading = values.contains { ["ORDER RESULT", "订单结果"].contains($0) }
    let stage: Stage
    if confirmationHeading && resultHeading {
      stage = .unknown
    } else if resultHeading {
      stage = .result
    } else if confirmationHeading {
      stage = .confirmation
    } else if values.contains(where: { ["EVENT CONTRACTS", "事件合约"].contains($0) }) {
      stage = .form
    } else {
      stage = .unknown
    }
    let anyMarket = unique(
      values.compactMap { value -> Market? in
        let tag = value.wholeMatch(of: /(?:(?:MARKET|市场|交易对):\s*)?(BTCUSDT|ETHUSDT)/)
        return tag.flatMap { Market(rawValue: String($0.1)) }
      })
    let explicitMarket = unique(
      values.compactMap { value -> Market? in
        let tag = value.wholeMatch(of: /(?:MARKET|市场|交易对):\s*(BTCUSDT|ETHUSDT)/)
        return tag.flatMap { Market(rawValue: String($0.1)) }
      })
    let anyDuration = unique(
      values.compactMap { value -> Horizon? in
        let match = value.wholeMatch(
          of: /(?:时间单位|合约时长|CONTRACT DURATION)\s*:?\s*(10|30)\s*(?:分钟|MIN|M)/)
        return match.flatMap { Int($0.1) }.flatMap(Horizon.init(rawValue:))
      })
    let explicitDuration = unique(
      values.compactMap { value -> Horizon? in
        let match = value.wholeMatch(
          of: /(?:合约时长|CONTRACT DURATION)\s*:?\s*(10|30)\s*(?:分钟|MIN|M)/)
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
    let market = stage == .confirmation && explicitMarket != anyMarket ? nil : anyMarket
    let duration = stage == .confirmation && explicitDuration != anyDuration ? nil : anyDuration
    return .init(
      stage: stage, market: market, candleMinutes: candle, duration: duration,
      direction: stage == .confirmation ? direction : nil,
      premium: stage == .confirmation ? premium : nil, displayedPayout: percent,
      totalPayout: stage == .confirmation ? multiple : nil, observedAt: time,
      conflictingHeadings: confirmationHeading && resultHeading)
  }
}
