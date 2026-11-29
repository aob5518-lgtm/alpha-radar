import AndroidDevice
import ExecutorCore
import Foundation

@main
struct Checks {
  static func main() throws {
    if CommandLine.arguments.count == 4, CommandLine.arguments[1] == "--settings-test" {
      let device = try AndroidDevice(
        serial: CommandLine.arguments[2], avd: CommandLine.arguments[3],
        sdk: AndroidDevice.defaultSDK)
      let start = ContinuousClock.now
      do {
        print("Verified emulator process: \(try device.windowProcessID())")
        print(try device.verifySettingsInput())
      } catch {
        FileHandle.standardError.write(Data("Settings verification failed: \(error)\n".utf8))
        exit(1)
      }
      print("Settings test elapsed: \(start.duration(to: .now))")
      return
    }
    if CommandLine.arguments.count == 3, CommandLine.arguments[1] == "--image-test" {
      let evidence = try ScreenEvidence.read(URL(fileURLWithPath: CommandLine.arguments[2]))
      print(evidence.stage.rawValue)
      return
    }
    try devices()
    try delivery()
    try evidence()
    print("Android executor checks passed")
  }

  static func devices() throws {
    let correct = "emulator-5554 device product:emu transport_id:6"
    let transport = try AndroidDevice.transport(
      in: correct + "\nphone device transport_id:7", serial: "emulator-5554")
    precondition(transport == "6")
    for bad in [
      correct + "\n" + correct, correct.replacingOccurrences(of: " device ", with: " offline "),
      "emulator-5556 device transport_id:1", "emulator-5554 device",
    ] {
      precondition((try? AndroidDevice.transport(in: bad, serial: "emulator-5554")) == nil)
    }
    let settings = try Hierarchy(
      data: Data(
        """
        <hierarchy>
          <node package="com.android.settings" enabled="true" text="搜索设置" bounds="[0,20][100,70]"/>
          <node package="com.binance.dev" enabled="true" text="搜索设置" bounds="[0,50][40,80]"/>
        </hierarchy>
        """.utf8))
    let button = try settings.uniqueNode(ids: [], labels: ["搜索设置"], enabledOnly: true)
    precondition(button.x == 50 && button.y == 45)
  }

  static func delivery() throws {
    let now = Date(timeIntervalSince1970: 1_800_000_000)
    let iso = ISO8601DateFormatter()
    let instant = ContinuousClock.now

    func payload(_ market: String, horizon: Int) -> [String: Any] {
      [
        "id": UUID().uuidString, "event_signal_id": UUID().uuidString,
        "signal_version": "event-signal-v1", "strategy_version": "event-semi-auto-v1",
        "market_instrument_id": UUID().uuidString, "symbol": market,
        "horizon_minutes": horizon, "direction": "higher",
        "signal_score": 95, "signal_reference_price": "10",
        "suggested_stake": "5", "minimum_payout": "1.80",
        "generated_at": iso.string(from: now), "created_at": iso.string(from: now),
        "execution_deadline": iso.string(from: now.addingTimeInterval(horizon == 10 ? 20 : 60)),
        "settings_snapshot": [
          "markets": ["BTCUSDT", "ETHUSDT"], "horizons": [10, 30], "minimum_score": 85,
          "fixed_stake": "5", "max_stake": "10", "minimum_payout_10m": "1.80",
          "minimum_payout_30m": "1.80", "max_drift_atr": "0.25",
        ],
      ]
    }
    func observation(_ intents: [[String: Any]], status: String, at time: Date) throws
      -> ProductionObservation
    {
      try Intent.decoder().decode(
        ProductionObservation.self,
        from: JSONSerialization.data(withJSONObject: [
          "intents": intents, "status": status, "server_time": iso.string(from: time),
        ]))
    }
    let btc = payload("BTCUSDT", horizon: 10)
    let eth = payload("ETHUSDT", horizon: 30)
    let both = try observation([btc, eth], status: "review", at: now)
    var inbox = ProductionInbox()
    let first = try inbox.accept(
      both, receivedAt: now, instant: instant, roundTrip: .milliseconds(50))
    precondition(first.map(\.intent.symbol) == [.btc, .eth] && both.supportsBatch)
    let openedForBTC = OrderEvidenceImport(intent: first[0].intent)
    precondition(openedForBTC.matches(inbox.active, at: instant, now: now))
    precondition(openedForBTC != OrderEvidenceImport(intent: first[0].intent))
    inbox.select(first[1].intent.id)
    precondition(!openedForBTC.matches(inbox.active, at: instant, now: now))
    precondition(!openedForBTC.matches(first[0], at: instant.advanced(by: .seconds(21)), now: now))
    let again = try inbox.accept(
      both, receivedAt: now, instant: instant, roundTrip: .milliseconds(10))
    precondition(again.isEmpty && inbox.active?.intent.symbol == .eth)
    inbox.prune(at: instant.advanced(by: .seconds(21)), now: now.addingTimeInterval(21))
    precondition(inbox.reviews.map(\.intent.symbol) == [.eth])
    let stopped = try observation([], status: "stopped", at: now)
    let afterStop = try inbox.accept(stopped, receivedAt: now, instant: instant, roundTrip: .zero)
    precondition(afterStop.isEmpty && inbox.reviews.isEmpty)
    precondition(!openedForBTC.matches(inbox.active, at: instant, now: now))
    var changed = eth
    changed["direction"] = "lower"
    let conflict = try observation([btc, eth, changed], status: "review", at: now)
    _ = try inbox.accept(conflict, receivedAt: now, instant: instant, roundTrip: .zero)
    precondition(inbox.reviews.map(\.intent.symbol) == [.btc])
    let legacy = try Intent.decoder().decode(
      ProductionObservation.self,
      from: JSONSerialization.data(withJSONObject: [
        "intent": btc, "status": "review", "server_time": iso.string(from: now),
      ]))
    precondition(!legacy.supportsBatch && legacy.intents.count == 1)
  }

  static func evidence() throws {
    let form = ScreenEvidence.parse(
      lines: [
        "事件合约", "BTCUSDT", "K线周期: 1分钟", "时间单位 10分钟", "收益率 80%", "HIGHER", "LOWER",
      ], at: .now)
    precondition(form.stage == .form && form.market == .btc && form.candleMinutes == 1)
    precondition(form.duration == .ten && form.displayedPayout == 80)
    precondition(form.totalPayout == nil && form.premium == nil && form.direction == nil)
    let conflicting = ScreenEvidence.parse(
      lines: [
        "订单确认", "BTCUSDT", "ETHUSDT", "时间单位 10分钟", "合约时长 30分钟", "显示 80%",
      ], at: .now)
    precondition(
      conflicting.market == nil && conflicting.duration == nil && conflicting.totalPayout == nil)
    let confirmation = ScreenEvidence.parse(
      lines: [
        "订单确认", "市场: ETHUSDT", "合约时长: 30分钟", "方向: LOWER", "权利金: 5 USDT",
        "总支付倍数: 1.82×",
      ], at: .now)
    precondition(confirmation.market == .eth && confirmation.duration == .thirty)
    precondition(confirmation.direction == .lower && confirmation.premium == 5)
    precondition(confirmation.totalPayout == Decimal(string: "1.82"))

    let intent = try Intent.simulation(market: .eth, horizon: .thirty)
    let matchingLines = [
      "订单确认", "市场: ETHUSDT", "合约时长: 30分钟", "方向: LOWER", "权利金: 10 USDT",
      "总支付倍数: 1.80×",
    ]
    let matching = ScreenEvidence.parse(lines: matchingLines, at: .now)
    precondition(
      ScreenEvidence.Field.allCases.allSatisfy { matching.check($0, against: intent) == .matches })
    precondition(confirmation.check(.premium, against: intent) == .differs)
    precondition(form.check(.market, against: intent) == .missing)
    let belowFloor = ScreenEvidence.parse(
      lines: Array(matchingLines.dropLast()) + ["总支付倍数: 1.79×"], at: .now)
    precondition(belowFloor.check(.payout, against: intent) == .belowMinimum)
    let percentOnly = ScreenEvidence.parse(
      lines: Array(matchingLines.dropLast()) + ["收益率 80%"], at: .now)
    precondition(percentOnly.check(.payout, against: intent) == .missing)
    let background = ScreenEvidence.parse(lines: ["订单确认", "ETHUSDT", "时间单位 30分钟"], at: .now)
    precondition(background.check(.market, against: intent) == .missing)
    precondition(background.check(.duration, against: intent) == .missing)
    let mixed = ScreenEvidence.parse(lines: matchingLines + ["订单结果"], at: .now)
    precondition(mixed.stage == .unknown && mixed.check(.payout, against: intent) == .missing)
    let result = ScreenEvidence.parse(lines: ["订单结果"] + matchingLines.dropFirst(), at: .now)
    precondition(result.stage == .result && result.check(.payout, against: intent) == .missing)
  }
}
