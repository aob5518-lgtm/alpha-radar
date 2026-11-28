import Foundation

public struct ProductionObservation: Decodable, Sendable {
  public enum Status: String, Decodable, Sendable { case stopped, waiting, review }

  public let status: Status
  public let serverTime: Date
  public let intent: Intent?

  private enum CodingKeys: String, CodingKey {
    case status, intent
    case serverTime = "server_time"
  }
}

public struct ActiveProductionReview: Sendable {
  public let intent: Intent
  public let receivedAt: Date
  public let receivedInstant: ContinuousClock.Instant
  public let expiresAt: ContinuousClock.Instant

  public func secondsRemaining(at instant: ContinuousClock.Instant, now: Date) -> Double {
    max(
      0,
      min(seconds(instant.duration(to: expiresAt)), intent.executionDeadline.timeIntervalSince(now))
    )
  }
}

private func seconds(_ duration: Duration) -> Double {
  let (seconds, attoseconds) = duration.components
  return Double(seconds) + Double(attoseconds) / 1e18
}

public struct ProductionInbox: Sendable {
  private struct Delivery: Sendable {
    let review: ActiveProductionReview
    var conflict = false
  }

  public private(set) var active: ActiveProductionReview?
  private var deliveries: [UUID: Delivery] = [:]

  public init() {}

  public mutating func clear() { active = nil }

  /// Returns a review only for a previously unseen UUID. Duplicates can refresh display,
  /// never extend its original local expiry or trigger another sound/window activation.
  public mutating func accept(
    _ observation: ProductionObservation, receivedAt: Date, instant: ContinuousClock.Instant,
    roundTrip: Duration
  ) throws -> ActiveProductionReview? {
    active = nil
    guard abs(receivedAt.timeIntervalSince(observation.serverTime)) <= 10,
      (observation.status == .review) == (observation.intent != nil),
      roundTrip >= .zero
    else { throw Stop.invalidIntent }
    deliveries = deliveries.filter {
      $0.value.review.expiresAt.advanced(by: .seconds(600)) > instant
    }
    guard let intent = observation.intent else { return nil }
    let previous = deliveries[intent.id]
    if var previous, previous.conflict || previous.review.intent != intent {
      previous.conflict = true
      deliveries[intent.id] = previous
      throw Stop.invalidIntent
    }

    // Server time precedes response delivery. Charging the full measured round trip is
    // conservative when the Mac clock trails the server.
    let effectiveNow = max(
      receivedAt, observation.serverTime.addingTimeInterval(seconds(roundTrip)))
    guard intent.createdAt <= observation.serverTime else { throw Stop.invalidIntent }
    try intent.validate(at: effectiveNow)
    let projected = instant.advanced(
      by: .seconds(intent.executionDeadline.timeIntervalSince(effectiveNow)))
    let expires = min(projected, previous?.review.expiresAt ?? projected)
    guard expires > instant else { throw Stop.expired }
    let review = ActiveProductionReview(
      intent: intent, receivedAt: previous?.review.receivedAt ?? receivedAt,
      receivedInstant: previous?.review.receivedInstant ?? instant, expiresAt: expires)
    deliveries[intent.id] = Delivery(review: review)
    active = review
    return previous == nil ? review : nil
  }
}

public enum OrderScreen: String, CaseIterable, Sendable {
  case unknown, futuresMenu, eventContracts, marketSelection, durationSelection
  case amountEntry, directionSelection, review, result, unexpectedDialog, authentication
}

public struct OrderObservation: Sendable {
  public let intentID: UUID
  public let screen: OrderScreen
  public let observedAt: Date
  public let market: Market?
  public let horizon: Horizon?
  public let direction: Direction?
  public let premium: Decimal?
  public let displayedPayoutPercent: Decimal?
  public let payoutMultiple: Decimal?

  public static func operatorReport(
    intentID: UUID, screen: OrderScreen, market: Market?, horizon: Horizon?, direction: Direction?,
    premium: String, displayedPayoutPercent: String, payoutMultiple: String, observedAt: Date
  ) -> Self {
    .init(
      intentID: intentID, screen: screen, observedAt: observedAt,
      market: market, horizon: horizon, direction: direction,
      premium: positive(premium), displayedPayoutPercent: positive(displayedPayoutPercent),
      payoutMultiple: positive(payoutMultiple))
  }

  private static func positive(_ input: String) -> Decimal? {
    guard let value = amount(input.trimmingCharacters(in: .whitespaces)), value > 0 else {
      return nil
    }
    return value
  }

  public struct Comparison: Sendable {
    public enum Status: Sendable { case unknown, matches, mismatch }

    public let market: Status
    public let horizon: Status
    public let direction: Status
    public let premium: Status
    public let payout: Status

    public var fieldsMatch: Bool {
      [market, horizon, direction, premium, payout].allSatisfy { $0 == .matches }
    }
  }

  public func compare(to intent: Intent, now: Date) -> Comparison {
    guard intent.id == intentID, screen == .review,
      intent.createdAt <= observedAt, observedAt <= now, now < intent.executionDeadline
    else {
      return .init(
        market: .unknown, horizon: .unknown, direction: .unknown, premium: .unknown,
        payout: .unknown)
    }
    func check<T>(_ value: T?, _ predicate: (T) -> Bool) -> Comparison.Status {
      guard let value else { return .unknown }
      return predicate(value) ? .matches : .mismatch
    }
    return .init(
      market: check(market) { $0 == intent.symbol },
      horizon: check(horizon) { $0 == intent.horizonMinutes },
      direction: check(direction) { $0 == intent.direction },
      premium: check(premium) { $0 == amount(intent.suggestedStake) },
      payout: check(payoutMultiple) { observed in
        guard let floor = amount(intent.minimumPayout) else { return false }
        return observed >= floor
      })
  }
}
