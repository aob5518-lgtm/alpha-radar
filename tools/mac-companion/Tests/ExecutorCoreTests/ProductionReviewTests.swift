import ExecutorCore
import Foundation

private let start = Date(timeIntervalSince1970: 1_796_000_000)

private func response(
  status: String = "review", serverOffset: TimeInterval = 0, withIntent: Bool = true,
  id: UUID, signal: UUID, instrument: UUID, symbol: String = "ETHUSDT"
) throws -> ProductionObservation {
  let formatter = ISO8601DateFormatter()
  let stamp: (Date) -> String = formatter.string(from:)
  let intent: [String: Any] = [
    "id": id.uuidString, "event_signal_id": signal.uuidString,
    "signal_version": "event-signal-v1", "strategy_version": "event-semi-auto-v1",
    "market_instrument_id": instrument.uuidString, "symbol": symbol,
    "horizon_minutes": 10, "direction": "lower",
    "signal_score": 95, "signal_reference_price": "100", "suggested_stake": "10",
    "minimum_payout": "1.80",
    "settings_snapshot": [
      "markets": [symbol], "horizons": [10], "minimum_score": 85,
      "fixed_stake": "10", "max_stake": "25", "minimum_payout_10m": "1.80",
      "minimum_payout_30m": "1.80", "max_drift_atr": "0.25",
    ],
    "generated_at": stamp(start.addingTimeInterval(-1)),
    "created_at": stamp(start),
    "execution_deadline": stamp(start.addingTimeInterval(20)),
  ]
  let poll: [String: Any] = [
    "status": status, "server_time": stamp(start.addingTimeInterval(serverOffset)),
    "intent": withIntent ? intent as Any : NSNull(),
  ]
  return try Intent.decoder().decode(
    ProductionObservation.self, from: JSONSerialization.data(withJSONObject: poll))
}

func acceptsOnlyFreshAuthorizedProductionIntents() throws {
  let id = UUID()
  let signal = UUID()
  let instrument = UUID()
  let instant = ContinuousClock.now
  let first = try response(id: id, signal: signal, instrument: instrument)
  var inbox = ProductionInbox()
  let received = try inbox.accept(
    first, receivedAt: start, instant: instant, roundTrip: .seconds(1))
  try expect(received?.intent.id == id)
  try expect(received?.intent.marketInstrumentId == instrument)
  try expect(received?.secondsRemaining(at: instant, now: start) == 19)

  // An ordinary duplicate may reappear after a disconnect or switch in local mode;
  // rolling the wall clock back must not extend the original deadline or sound again.
  inbox.clear()
  try expect(inbox.active == nil)
  let duplicate = try inbox.accept(
    first, receivedAt: start.addingTimeInterval(-1), instant: instant.advanced(by: .seconds(3)),
    roundTrip: .zero)
  try expect(duplicate == nil)
  try expect(inbox.active?.expiresAt == received?.expiresAt)
  try expect(inbox.active?.receivedInstant == received?.receivedInstant)
  try expect(
    inbox.active?.secondsRemaining(at: instant.advanced(by: .seconds(19)), now: start) == 0)
  try expect(inbox.active?.secondsRemaining(at: instant, now: start.addingTimeInterval(20)) == 0)

  let stopped = try response(
    status: "stopped", withIntent: false, id: id, signal: signal, instrument: instrument)
  let stopResult = try inbox.accept(stopped, receivedAt: start, instant: instant, roundTrip: .zero)
  try expect(stopResult == nil && inbox.active == nil)
  let improper = try response(status: "waiting", id: id, signal: signal, instrument: instrument)
  try expect(throws: .invalidIntent) {
    _ = try inbox.accept(improper, receivedAt: start, instant: instant, roundTrip: .zero)
  }
  try expect(throws: .expired) {
    _ = try inbox.accept(
      first, receivedAt: start, instant: instant.advanced(by: .seconds(20)), roundTrip: .zero)
  }
  let expired = try response(serverOffset: 19, id: id, signal: signal, instrument: instrument)
  try expect(throws: .expired) {
    _ = try inbox.accept(
      expired, receivedAt: start.addingTimeInterval(19), instant: instant,
      roundTrip: .seconds(1))
  }
  try expect(inbox.active == nil)
}

func quarantinesConflictingProductionIdentity() throws {
  let id = UUID()
  let signal = UUID()
  let instrument = UUID()
  let instant = ContinuousClock.now
  var inbox = ProductionInbox()
  let original = try response(id: id, signal: signal, instrument: instrument)
  _ = try inbox.accept(original, receivedAt: start, instant: instant, roundTrip: .zero)
  let conflict = try response(id: id, signal: signal, instrument: UUID())
  for value in [conflict, original] {
    try expect(throws: .invalidIntent) {
      _ = try inbox.accept(value, receivedAt: start, instant: instant, roundTrip: .zero)
    }
    try expect(inbox.active == nil)
  }
  let different = try response(id: UUID(), signal: UUID(), instrument: instrument)
  let accepted = try inbox.accept(different, receivedAt: start, instant: instant, roundTrip: .zero)
  try expect(accepted?.intent.id == different.intent?.id)
}

func comparesOnlyIndependentManualReviewFields() throws {
  let intent = try Intent.simulation(at: start, market: .eth, horizon: .ten)
  func report(
    id: UUID? = nil, screen: OrderScreen = .review, market: Market? = .eth,
    horizon: Horizon? = .ten,
    direction: Direction? = .lower, premium: String = "10", percent: String = "",
    multiple: String = "1.80", observedAt: Date = start
  ) -> OrderObservation {
    .operatorReport(
      intentID: id ?? intent.id, screen: screen, market: market, horizon: horizon,
      direction: direction, premium: premium, displayedPayoutPercent: percent,
      payoutMultiple: multiple,
      observedAt: observedAt)
  }
  try expect(report().compare(to: intent, now: start).fieldsMatch)
  let blank = report(market: nil, horizon: nil, direction: nil, premium: "", multiple: "")
  let unknown = blank.compare(to: intent, now: start)
  try expect(!unknown.fieldsMatch)
  try expect(
    unknown.market == .unknown && unknown.horizon == .unknown && unknown.direction == .unknown)
  try expect(unknown.premium == .unknown && unknown.payout == .unknown)
  let mismatch = report(
    market: .btc, horizon: .thirty, direction: .higher, premium: "11", multiple: "1.79"
  )
  .compare(to: intent, now: start)
  try expect(
    [mismatch.market, mismatch.horizon, mismatch.direction, mismatch.premium, mismatch.payout]
      .allSatisfy { $0 == .mismatch })
  let rate = report(percent: "80", multiple: "")
  try expect(rate.displayedPayoutPercent == 80 && rate.payoutMultiple == nil)
  try expect(rate.compare(to: intent, now: start).payout == .unknown)
  for screen in OrderScreen.allCases where screen != .review {
    try expect(report(screen: screen).compare(to: intent, now: start).market == .unknown)
  }
  try expect(report(id: UUID()).compare(to: intent, now: start).market == .unknown)
  try expect(
    report(observedAt: start.addingTimeInterval(1)).compare(to: intent, now: start).market
      == .unknown)
  try expect(report().compare(to: intent, now: intent.executionDeadline).market == .unknown)
}
