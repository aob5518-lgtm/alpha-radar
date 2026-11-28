import ExecutorCore
import Foundation

private let start = Date(timeIntervalSince1970: 1_796_000_000)

private func stamp(_ date: Date) -> String { ISO8601DateFormatter().string(from: date) }

private func frozen(
  id: UUID, signal: UUID = UUID(), instrument: UUID = UUID(), symbol: String = "ETHUSDT",
  deadline: TimeInterval = 20
) -> [String: Any] {
  [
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
    "execution_deadline": stamp(start.addingTimeInterval(deadline)),
  ]
}

private func response(
  _ intents: [[String: Any]], status: String = "review", serverOffset: TimeInterval = 0,
  legacy: Bool = false
) throws -> ProductionObservation {
  var poll: [String: Any] = [
    "status": status, "server_time": stamp(start.addingTimeInterval(serverOffset)),
    "intent": intents.first.map { $0 as Any } ?? NSNull(),
  ]
  if !legacy { poll["intents"] = intents }
  return try Intent.decoder().decode(
    ProductionObservation.self, from: JSONSerialization.data(withJSONObject: poll))
}

func acceptsOnlyFreshAuthorizedProductionIntents() throws {
  let id = UUID()
  let instrument = UUID()
  let instant = ContinuousClock.now
  let item = frozen(id: id, instrument: instrument)
  let first = try response([item], legacy: true)
  var inbox = ProductionInbox()
  let received = try inbox.accept(
    first, receivedAt: start, instant: instant, roundTrip: .seconds(1))
  try expect(received.map(\.intent.id) == [id])
  try expect(received.first?.intent.marketInstrumentId == instrument)
  try expect(received.first?.secondsRemaining(at: instant, now: start) == 19)

  // An ordinary duplicate may reappear after a disconnect or switch in local mode;
  // rolling the wall clock back must not extend the original deadline or sound again.
  inbox.clear()
  try expect(inbox.active == nil)
  let duplicate = try inbox.accept(
    first, receivedAt: start.addingTimeInterval(-1), instant: instant.advanced(by: .seconds(3)),
    roundTrip: .zero)
  try expect(duplicate.isEmpty)
  try expect(inbox.active?.expiresAt == received.first?.expiresAt)
  try expect(inbox.active?.receivedInstant == received.first?.receivedInstant)
  try expect(
    inbox.active?.secondsRemaining(at: instant.advanced(by: .seconds(19)), now: start) == 0)
  try expect(inbox.active?.secondsRemaining(at: instant, now: start.addingTimeInterval(20)) == 0)

  let stopped = try response([], status: "stopped", legacy: true)
  let stopResult = try inbox.accept(stopped, receivedAt: start, instant: instant, roundTrip: .zero)
  try expect(stopResult.isEmpty && inbox.active == nil)
  let improper = try response([item], status: "waiting")
  try expect(throws: .invalidIntent) {
    _ = try inbox.accept(improper, receivedAt: start, instant: instant, roundTrip: .zero)
  }
  let locallyExpired = try inbox.accept(
    first, receivedAt: start, instant: instant.advanced(by: .seconds(20)), roundTrip: .zero)
  try expect(locallyExpired.isEmpty)
  let expired = try response([item], serverOffset: 19)
  let transitExpired = try inbox.accept(
    expired, receivedAt: start.addingTimeInterval(19), instant: instant.advanced(by: .seconds(20)),
    roundTrip: .seconds(1))
  try expect(transitExpired.isEmpty)
  try expect(inbox.active == nil)
}

func managesMultipleProductionReviews() throws {
  let btc = UUID()
  let eth = UUID()
  let first = frozen(id: btc, symbol: "BTCUSDT", deadline: 10)
  let second = frozen(id: eth, deadline: 30)
  let instant = ContinuousClock.now
  var inbox = ProductionInbox()
  func poll(_ intents: [[String: Any]], status: String = "review", offset: Int = 0) throws -> [UUID]
  {
    let time = start.addingTimeInterval(TimeInterval(offset))
    return try inbox.accept(
      response(intents, status: status, serverOffset: TimeInterval(offset)), receivedAt: time,
      instant: instant.advanced(by: .seconds(offset)), roundTrip: .zero
    ).map(\.intent.id)
  }
  let delivery = try poll([first, second, first])
  try expect(delivery == [btc, eth] && inbox.active?.intent.id == btc)
  inbox.select(eth)
  let repeated = try poll([first, second], offset: 2)
  try expect(repeated.isEmpty && inbox.active?.intent.id == eth)
  inbox.select(btc)
  inbox.prune(at: instant.advanced(by: .seconds(10)), now: start.addingTimeInterval(10))
  try expect(inbox.reviews.map(\.intent.id) == [eth] && inbox.active?.intent.id == eth)
  let expiredWithPeer = try poll([first, second], offset: 11)
  try expect(expiredWithPeer.isEmpty && inbox.reviews.map(\.intent.id) == [eth])
  let stopped = try poll([], status: "stopped", offset: 12)
  try expect(stopped.isEmpty && inbox.selectedID == nil && inbox.reviews.isEmpty)
  let authorized = try poll([second], offset: 13)
  try expect(authorized.isEmpty && inbox.active?.intent.id == eth)
  let waiting = try poll([], status: "waiting", offset: 14)
  try expect(waiting.isEmpty && inbox.reviews.isEmpty)
}

func quarantinesConflictingProductionIdentity() throws {
  let id = UUID()
  let peerID = UUID()
  let original = frozen(id: id)
  let conflict = frozen(id: id)
  let peer = frozen(id: peerID, symbol: "BTCUSDT")
  let instant = ContinuousClock.now
  var inbox = ProductionInbox()
  let delivered = try inbox.accept(
    response([original, conflict, peer]), receivedAt: start, instant: instant, roundTrip: .zero)
  try expect(delivered.map(\.intent.id) == [peerID])
  try expect(inbox.reviews.map(\.intent.id) == [peerID])
  let replay = try inbox.accept(
    response([original, peer]), receivedAt: start, instant: instant, roundTrip: .zero)
  try expect(replay.isEmpty && inbox.active?.intent.id == peerID)

  var nextPoll = ProductionInbox()
  _ = try nextPoll.accept(
    response([original, peer]), receivedAt: start, instant: instant, roundTrip: .zero)
  let replaced = try nextPoll.accept(
    response([conflict, peer]), receivedAt: start, instant: instant, roundTrip: .zero)
  try expect(replaced.isEmpty && nextPoll.reviews.map(\.intent.id) == [peerID])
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
  // Evidence from the supplied main screen. No order terms are inferred from the buttons.
  let mainScreen = OrderObservation.operatorReport(
    intentID: intent.id, screen: .eventContracts, market: .btc, horizon: .ten,
    direction: nil, premium: "", displayedPayoutPercent: "80", payoutMultiple: "",
    observedAt: start, chartIntervalMinutes: 1)
  try expect(mainScreen.chartIntervalMinutes == 1 && mainScreen.horizon == .ten)
  try expect(mainScreen.displayedPayoutPercent == 80 && mainScreen.payoutMultiple == nil)
  try expect(mainScreen.premium == nil && mainScreen.direction == nil)
  try expect(mainScreen.compare(to: intent, now: start).market == .unknown)
  for screen in OrderScreen.allCases where screen != .review {
    try expect(report(screen: screen).compare(to: intent, now: start).market == .unknown)
  }
  try expect(report(id: UUID()).compare(to: intent, now: start).market == .unknown)
  try expect(
    report(observedAt: start.addingTimeInterval(1)).compare(to: intent, now: start).market
      == .unknown)
  try expect(report().compare(to: intent, now: intent.executionDeadline).market == .unknown)
}
