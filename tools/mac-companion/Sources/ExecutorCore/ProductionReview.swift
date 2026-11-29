import Foundation

public struct ProductionObservation: Decodable, Sendable {
  public enum Status: String, Decodable, Sendable { case stopped, waiting, review }

  public let status: Status
  public let serverTime: Date
  public let intents: [Intent]
  public let supportsBatch: Bool

  private enum CodingKeys: String, CodingKey {
    case status, intent, intents
    case serverTime = "server_time"
  }

  public init(from decoder: any Decoder) throws {
    let values = try decoder.container(keyedBy: CodingKeys.self)
    status = try values.decode(Status.self, forKey: .status)
    serverTime = try values.decode(Date.self, forKey: .serverTime)
    supportsBatch = values.contains(.intents)
    if supportsBatch {
      intents = try values.decode([Intent].self, forKey: .intents)
    } else if let intent = try values.decodeIfPresent(Intent.self, forKey: .intent) {
      intents = [intent]
    } else {
      intents = []
    }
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

  public private(set) var reviews: [ActiveProductionReview] = []
  public private(set) var selectedID: UUID?
  public var active: ActiveProductionReview? { reviews.first { $0.intent.id == selectedID } }
  public var nextExpiry: ContinuousClock.Instant? { reviews.map(\.expiresAt).min() }
  private var deliveries: [UUID: Delivery] = [:]

  public init() {}

  public mutating func clear() { replaceReviews([]) }

  public mutating func select(_ id: UUID) {
    if reviews.contains(where: { $0.intent.id == id }) { selectedID = id }
  }

  public mutating func prune(at instant: ContinuousClock.Instant, now: Date) {
    replaceReviews(reviews.filter { $0.secondsRemaining(at: instant, now: now) > 0 })
  }

  private mutating func replaceReviews(_ current: [ActiveProductionReview]) {
    reviews = current
    if !current.contains(where: { $0.intent.id == selectedID }) {
      selectedID = current.first?.intent.id
    }
  }

  /// Returns newly delivered UUIDs in server order. A repeated UUID can shorten, but
  /// cannot extend, its original local deadline or trigger another alert.
  public mutating func accept(
    _ observation: ProductionObservation, receivedAt: Date, instant: ContinuousClock.Instant,
    roundTrip: Duration
  ) throws -> [ActiveProductionReview] {
    guard abs(receivedAt.timeIntervalSince(observation.serverTime)) <= 10,
      (observation.status == .review) == !observation.intents.isEmpty,
      roundTrip >= .zero
    else {
      clear()
      throw Stop.invalidIntent
    }
    deliveries = deliveries.filter {
      $0.value.review.expiresAt.advanced(by: .seconds(600)) > instant
    }

    let effectiveNow = max(
      receivedAt, observation.serverTime.addingTimeInterval(seconds(roundTrip)))
    var current: [ActiveProductionReview] = []
    var newlyDelivered: Set<UUID> = []
    var seen: [UUID: Intent] = [:]
    for intent in observation.intents {
      if let first = seen[intent.id] {
        if first != intent, var delivery = deliveries[intent.id] {
          delivery.conflict = true
          deliveries[intent.id] = delivery
        }
        continue
      }
      seen[intent.id] = intent
      let isNew = deliveries[intent.id] == nil
      if let review = accept(
        intent, at: effectiveNow, observationTime: observation.serverTime,
        receivedAt: receivedAt, instant: instant)
      {
        current.append(review)
        if isNew { newlyDelivered.insert(intent.id) }
      }
    }
    current = current.filter { deliveries[$0.intent.id]?.conflict == false }
    replaceReviews(current)
    return current.filter { newlyDelivered.contains($0.intent.id) }
  }

  private mutating func accept(
    _ intent: Intent, at effectiveNow: Date, observationTime: Date, receivedAt: Date,
    instant: ContinuousClock.Instant
  ) -> ActiveProductionReview? {
    let previous = deliveries[intent.id]
    if var previous, previous.conflict || previous.review.intent != intent {
      previous.conflict = true
      deliveries[intent.id] = previous
      return nil
    }

    // Server time precedes response delivery. Charging the full measured round trip is
    // conservative when the Mac clock trails the server.
    guard intent.createdAt <= observationTime, (try? intent.validate(at: effectiveNow)) != nil
    else { return nil }
    let projected = instant.advanced(
      by: .seconds(intent.executionDeadline.timeIntervalSince(effectiveNow)))
    let expires = min(projected, previous?.review.expiresAt ?? projected)
    guard expires > instant else { return nil }
    let review = ActiveProductionReview(
      intent: intent, receivedAt: previous?.review.receivedAt ?? receivedAt,
      receivedInstant: previous?.review.receivedInstant ?? instant, expiresAt: expires)
    deliveries[intent.id] = Delivery(review: review)
    return review
  }
}
