import AppKit
import ExecutorCore
import OSLog
import SwiftUI

@main
struct AlphaRadarMac: App {
  var body: some Scene {
    Window("Alpha Radar Mac Executor", id: "executor") {
      Panel()
    }
    .defaultSize(width: 650, height: 640)
    .windowResizability(.contentMinSize)
  }
}

private enum Mode: String, CaseIterable {
  case observe = "OBSERVE"
  case dryRun = "DRY_RUN"
  case assisted = "ASSISTED"
  case auto = "AUTO"
}

extension Direction {
  fileprivate var localized: String { self == .higher ? "上涨" : "下跌" }
}

private struct ProductionTiming {
  var status: String
  var summary: String
  var pending = true
  var mirrorActivatedAt: ContinuousClock.Instant?
}

private struct Panel: View {
  private static let log = Logger(subsystem: "com.alpha-radar.mac-executor", category: "workflow")
  private static let journal = SimulationJournal(
    directory: URL.applicationSupportDirectory.appending(
      path: "Alpha Radar Mac Executor/Simulation")
  )
  private let workflow = MockWorkflow(journal: Self.journal)

  @AppStorage("cloudOrigin") private var cloudOrigin = ""
  @AppStorage("emergencyStop") private var emergencyStop = false
  @State private var mode: Mode = .observe
  @State private var pairingDigest = ""
  @State private var inbox = ProductionInbox()
  @State private var reconciliationID: UUID?
  @State private var productionActivation: Task<Void, Never>?
  @State private var productionTiming: [UUID: ProductionTiming] = [:]
  @State private var connection = "未连接"
  @State private var diagnostic = Mirroring.check()
  @State private var lastResult = "尚无结果"
  @State private var latency = ""
  @State private var fixture: Intent?
  @State private var reviewed = false
  @State private var mockMarket: Market = .btc
  @State private var mockHorizon: Horizon = .ten
  @State private var observedMarket: Market = .btc
  @State private var observedHorizon: Horizon = .ten
  @State private var observedDirection: Direction = .higher
  @State private var premium = ""
  @State private var payout = ""
  @State private var drift = "0"
  @State private var outcome: MockOutcome = .success
  @State private var gates = Gates()
  @State private var modal = false
  @State private var preparationStart: Date?
  @State private var generation = UUID()
  @State private var mirrorTask: Task<Void, Never>?
  @State private var mirrorGeneration = UUID()
  @State private var physicalResult = "尚未测试"

  var body: some View {
    ScrollView {
      VStack(alignment: .leading, spacing: 18) {
        HStack {
          Text("Alpha Radar Mac Executor").font(.title2.bold())
          Spacer()
          Button(emergencyStop ? "解除本地急停" : "Emergency Stop") {
            emergencyStop.toggle()
            reset()
            Self.log.notice("local_stop active=\(emergencyStop)")
          }
          .tint(emergencyStop ? .orange : .red)
          .buttonStyle(.borderedProminent)
        }
        Picker("模式", selection: $mode) {
          ForEach(Mode.allCases, id: \.self) { Text($0.rawValue).tag($0) }
        }
        .pickerStyle(.segmented)
        .onChange(of: mode) { previous, selected in
          if previous.receivesProduction, selected.receivesProduction {
            cancelFixtureDiagnostics()
          } else {
            reset()
          }
        }
        if emergencyStop { Text("本地已急停").foregroundStyle(.red).bold() }
        HStack {
          LabeledContent("云端", value: mode.receivesProduction ? connection : "离线")
          Divider().frame(height: 15)
          LabeledContent("镜像窗口", value: diagnostic.visible > 0 ? "已检测到" : "未检测到")
        }
        if mode.receivesProduction {
          observePanel
          physicalPanel
        } else if mode == .dryRun {
          mockPanel
        } else {
          Text("AUTO 已锁定。需要平台授权、独立字段读回及执行认领和对账。")
            .foregroundStyle(.secondary)
          physicalPanel
        }
        LabeledContent("最近结果", value: lastResult)
        if !latency.isEmpty { Text(latency).font(.caption.monospacedDigit()) }
      }
      .padding(24)
    }
    .frame(minWidth: 570, minHeight: 490)
    .onChange(of: cloudOrigin) { if mode.receivesProduction { reset() } }
    .onReceive(
      NSWorkspace.shared.notificationCenter.publisher(for: NSWorkspace.willSleepNotification)
    ) { _ in
      reset()
    }
    .onDisappear { reset() }
    .task(id: inbox.nextExpiry) {
      guard let expiry = inbox.nextExpiry else { return }
      do {
        try await ContinuousClock().sleep(until: expiry)
      } catch {
        return
      }
      guard inbox.nextExpiry == expiry, !Task.isCancelled else { return }
      inbox.prune(at: .now, now: .now)
      discardInactiveProduction()
      if inbox.reviews.isEmpty { lastResult = "意图已过期" }
    }
    .task(id: generation) {
      let active = generation
      let clock = ContinuousClock()
      while !Task.isCancelled {
        diagnostic = Mirroring.check()
        if mode.receivesProduction, !emergencyStop, !cloudOrigin.isEmpty {
          do {
            let cloud = try Cloud(origin: cloudOrigin)
            let sent = clock.now
            let value = try await cloud.observe()
            let received = clock.now
            guard active == generation, !Task.isCancelled else { return }
            let fresh = try inbox.accept(
              value, receivedAt: .now, instant: received, roundTrip: sent.duration(to: received))
            connection = value.status == .stopped ? "服务器已停止" : "已连接"
            discardInactiveProduction()
            if let selection = inbox.selectedID { reconciliationID = selection }
            if value.status == .stopped {
              clearProduction("服务器已停止")
            } else if !fresh.isEmpty {
              receiveProduction(fresh, generation: active)
            } else if value.status == .review, inbox.reviews.isEmpty {
              lastResult = "已无可审阅的意图"
            }
          } catch {
            guard active == generation, !Task.isCancelled else { return }
            connection = "不可用 · 检查配对及连接"
            clearProduction("当前无法确认服务器授权")
          }
        }
        try? await Task.sleep(for: .seconds(3))
      }
    }
  }

  private var physicalPanel: some View {
    GroupBox("镜像与真机验证") {
      VStack(alignment: .leading, spacing: 8) {
        LabeledContent("辅助功能", value: diagnostic.accessibility ? "已授权" : "未授权")
        LabeledContent("屏幕录制", value: diagnostic.capturePermission ? "已授权" : "未授权")
        LabeledContent("独立读回", value: physicalResult)
        if mode == .observe {
          HStack {
            Button("激活 iPhone 镜像") { runPhysical(.activate) }
            Button("读取测试页") { runPhysical(.inspect) }
            Button("验证测试页输入") { runPhysical(.testInput) }
          }
          .disabled(emergencyStop || mirrorTask != nil || inbox.active != nil)
          Text("请先用 iPhone Safari 打开配套测试页。实测只点击该页的测试按钮。")
            .font(.caption).foregroundStyle(.secondary)
        }
      }
      .padding(8)
    }
  }

  private enum PhysicalAction { case activate, inspect, testInput }

  private func runPhysical(_ action: PhysicalAction) {
    guard !emergencyStop, mode == .observe, mirrorTask == nil, inbox.active == nil else { return }
    let operation = UUID()
    mirrorGeneration = operation
    physicalResult = "验证中"
    mirrorTask = Task { @MainActor in
      defer { if mirrorGeneration == operation { mirrorTask = nil } }
      do {
        switch action {
        case .testInput:
          let proof = try await NativeMirroring.testFixture {
            mirrorGeneration == operation && !emergencyStop && mode == .observe
          }
          guard mirrorGeneration == operation else { return }
          physicalResult = "真机输入已独立读回 · \(proof.inputToReadbackMs) ms"
          Self.log.info(
            "phy_test readback=confirmed activation_ms=\(proof.activationMs) input_to_readback_ms=\(proof.inputToReadbackMs)"
          )
        case .inspect:
          let state = try await NativeMirroring.inspectFixture()
          guard mirrorGeneration == operation else { return }
          switch state {
          case .ready: physicalResult = "真机测试页 · 已看到测试按钮"
          case .passed: physicalResult = "真机测试页 · 已看到输入接收标记"
          case .unknown: throw MirrorTestError.unexpectedScreen
          }
        case .activate:
          let elapsed = try await NativeMirroring.activate()
          guard mirrorGeneration == operation else { return }
          physicalResult = "镜像已激活 · \(elapsed) ms · 设备内容待核验"
          Self.log.info("phy_test activation_ms=\(elapsed)")
        }
      } catch {
        guard mirrorGeneration == operation else { return }
        let code = (error as? MirrorTestError)?.rawValue ?? "unconfirmed"
        physicalResult = "已停止 · \(code)"
        Self.log.notice("phy_test stopped=\(code, privacy: .public)")
      }
    }
  }

  private var observePanel: some View {
    GroupBox("生产信号") {
      VStack(alignment: .leading, spacing: 10) {
        TimelineView(.periodic(from: .now, by: 0.25)) { context in
          let now = max(context.date, .now)
          let instant = ContinuousClock.now
          let valid = inbox.reviews.filter { $0.secondsRemaining(at: instant, now: now) > 0 }
          if !emergencyStop,
            let review = valid.first(where: { $0.intent.id == inbox.selectedID }) ?? valid.first
          {
            productionReview(
              review, choices: valid,
              remaining: Int(review.secondsRemaining(at: instant, now: now).rounded(.up)))
          } else {
            Text("等待可审阅的生产信号").foregroundStyle(.secondary)
            if let id = reconciliationID, !emergencyStop,
              let cloud = try? Cloud(origin: cloudOrigin), let url = cloud.ledgerURL(for: id)
            {
              Link("在台账对账 · 上一条意图 \(id.uuidString.prefix(8))", destination: url)
            }
          }
        }
        DisclosureGroup("设备配对") { pairingControls }
      }
      .padding(8)
    }
  }

  private func productionReview(
    _ review: ActiveProductionReview, choices: [ActiveProductionReview], remaining: Int
  ) -> some View {
    let intent = review.intent
    return VStack(alignment: .leading, spacing: 8) {
      if choices.count > 1 {
        Picker(
          "可审阅意图（\(choices.count)）",
          selection: Binding(
            get: { intent.id },
            set: {
              inbox.select($0)
              reconciliationID = inbox.selectedID
            }
          )
        ) {
          ForEach(choices, id: \.intent.id) { choice in
            let option = choice.intent
            Text(
              "\(option.symbol.rawValue) · \(option.horizonMinutes.rawValue)m · \(option.direction.localized) · \(option.id.uuidString.prefix(8))"
            ).tag(option.id)
          }
        }
      }
      intentSummary(intent, remaining: remaining)
      Text("信号参考价 \(intent.signalReferencePrice) · 意图 \(intent.id.uuidString.lowercased())")
        .font(.caption.monospaced()).textSelection(.enabled)
      if let cloud = try? Cloud(origin: cloudOrigin), let url = cloud.ledgerURL(for: intent.id) {
        Link("打开此意图与人工台账", destination: url)
        Text("实际订单只需在台账登记一次。市场不符须单独对账。")
          .font(.caption).foregroundStyle(.secondary)
      }
      if let timing = productionTiming[intent.id] {
        Text(timing.status).font(.caption)
        Text(timing.summary).font(.caption.monospacedDigit())
      }
      if mode == .assisted {
        DisclosureGroup("可选 · 本地人工核对") {
          ManualOrderReview(intent: intent) { recordReviewReady(for: intent.id) }
        }
        .id(intent.id)
      }
    }
  }

  private var pairingControls: some View {
    VStack(alignment: .leading, spacing: 8) {
      TextField("https://", text: $cloudOrigin)
      HStack {
        Button("生成设备配对指纹") {
          do {
            let digest = try Cloud(origin: cloudOrigin).fingerprint()
            reset()
            pairingDigest = digest
            lastResult = "设备凭据已保存到本机钥匙串"
          } catch { lastResult = "配对失败 · 检查网址和钥匙串" }
        }
        Button("移除本机凭据") {
          do {
            try Cloud(origin: cloudOrigin).forget()
            reset()
            lastResult = "钥匙串凭据已移除"
          } catch { lastResult = "钥匙串操作失败" }
        }
      }
      if !pairingDigest.isEmpty {
        Text(pairingDigest).font(.caption.monospaced()).textSelection(.enabled)
      }
    }
  }

  private var mockPanel: some View {
    GroupBox("SIMULATION ONLY") {
      VStack(alignment: .leading, spacing: 10) {
        HStack {
          marketPicker("模拟市场", selection: $mockMarket)
          horizonPicker("模拟期限", selection: $mockHorizon)
          Button("加载模拟意图", action: loadMock).disabled(emergencyStop)
        }
        if let fixture {
          TimelineView(.periodic(from: .now, by: 1)) { intentLabel(fixture, now: $0.date) }
          Divider()
          HStack {
            marketPicker("界面市场", selection: $observedMarket)
            horizonPicker("界面期限", selection: $observedHorizon)
            Picker("界面方向", selection: $observedDirection) {
              ForEach(Direction.allCases, id: \.self) { Text($0.rawValue.uppercased()).tag($0) }
            }
          }
          HStack {
            TextField("界面保费", text: $premium)
            TextField("界面赔付倍数", text: $payout)
            TextField("漂移 (ATR)", text: $drift)
          }
          HStack {
            Toggle("异常弹窗", isOn: $modal)
            Toggle("模拟断线", isOn: Binding(get: { !gates.connected }, set: { gates.connected = !$0 }))
            Toggle("服务器停机", isOn: $gates.serverStop)
            Toggle(
              "信号过期",
              isOn: Binding(get: { !gates.signalCurrent }, set: { gates.signalCurrent = !$0 }))
          }
          HStack {
            Picker("结果", selection: $outcome) {
              ForEach(MockOutcome.allCases, id: \.self) { Text($0.rawValue).tag($0) }
            }
            Button("核验模拟参数") { runMock(fixture, confirm: false) }
            Button("确认模拟", role: .none) { runMock(fixture, confirm: true) }
              .disabled(!reviewed || emergencyStop)
          }
        }
      }
      .padding(8)
    }
  }

  private func intentLabel(_ intent: Intent, now: Date) -> some View {
    intentSummary(intent, remaining: max(0, Int(intent.executionDeadline.timeIntervalSince(now))))
  }

  private func intentSummary(_ intent: Intent, remaining: Int) -> some View {
    VStack(alignment: .leading, spacing: 4) {
      Text(
        "\(intent.symbol.rawValue) · 合约 \(intent.horizonMinutes.rawValue) 分钟 · \(intent.direction.localized)"
      )
      .font(.headline)
      Text(
        "保费 \(intent.suggestedStake) · 最低赔付 \(intent.minimumPayout)× · 评分 \(intent.signalScore) · 剩余 \(remaining) 秒"
      )
      .monospacedDigit()
    }
  }

  private func marketPicker(_ label: String, selection: Binding<Market>) -> some View {
    Picker(label, selection: selection) {
      ForEach(Market.allCases, id: \.self) { Text($0.rawValue).tag($0) }
    }
  }

  private func horizonPicker(_ label: String, selection: Binding<Horizon>) -> some View {
    Picker(label, selection: selection) {
      ForEach(Horizon.allCases, id: \.self) { Text("\($0.rawValue)m").tag($0) }
    }
  }

  private func reset() {
    generation = UUID()
    clearProduction()
    cancelFixtureDiagnostics()
    physicalResult = emergencyStop ? "本地已急停" : "尚未测试"
    pairingDigest = ""
    connection = "未连接"
    reviewed = false
    fixture = nil
    latency = ""
  }

  private func clearProduction(_ result: String? = nil) {
    inbox.clear()
    reconciliationID = nil
    discardInactiveProduction()
    if let result, lastResult != result { lastResult = result }
  }

  private func discardInactiveProduction() {
    let ids = Set(inbox.reviews.map(\.intent.id))
    productionTiming = productionTiming.filter { ids.contains($0.key) }
    if ids.isEmpty {
      productionActivation?.cancel()
      productionActivation = nil
    }
  }

  private func receiveProduction(_ fresh: [ActiveProductionReview], generation active: UUID) {
    cancelFixtureDiagnostics()
    for review in fresh {
      let signalToIntent = Int(
        review.intent.createdAt.timeIntervalSince(review.intent.generatedAt) * 1_000)
      let wallReceipt = review.receivedAt.timeIntervalSince(review.intent.createdAt)
      let receipt = wallReceipt >= 0 ? "\(Int(wallReceipt * 1_000)) ms" : "时钟未同步"
      productionTiming[review.intent.id] = ProductionTiming(
        status: "正在唤起已有镜像窗口", summary: "信号→意图 \(signalToIntent) ms · 意图→Mac \(receipt)")
    }
    lastResult = "已收到 \(fresh.count) 条生产意图"
    NSSound.beep()
    let soundRequestedAt = ContinuousClock.now
    for review in fresh {
      let id = review.intent.id.uuidString
      let created = review.intent.createdAt
      let receipt = review.receivedAt.timeIntervalSince(created)
      let receiptMs = receipt >= 0 ? String(Int(receipt * 1_000)) : "clock_skew"
      let soundMs = durationMs(review.receivedInstant.duration(to: soundRequestedAt))
      Self.log.notice(
        "production_intent_received intent_id=\(id, privacy: .private(mask: .hash)) intent_to_receipt_ms=\(receiptMs, privacy: .public) receipt_to_sound_request_ms=\(soundMs)"
      )
    }
    // One activation is enough for all newly arrived UUIDs in the same poll.
    let pending = inbox.reviews.filter { productionTiming[$0.intent.id]?.pending == true }
    productionActivation?.cancel()
    productionActivation = Task { @MainActor in
      guard !Task.isCancelled,
        pending.contains(where: {
          reviewIsCurrent($0.intent.id, generation: active)
        })
      else { return }
      let activated: ContinuousClock.Instant?
      do {
        _ = try await NativeMirroring.activate()
        activated = .now
      } catch {
        activated = nil
      }
      guard !Task.isCancelled, active == generation else { return }
      for review in pending where reviewIsCurrent(review.intent.id, generation: active) {
        let id = review.intent.id
        productionTiming[id]?.pending = false
        if let activated {
          let elapsed = durationMs(review.receivedInstant.duration(to: activated))
          productionTiming[id]?.mirrorActivatedAt = activated
          productionTiming[id]?.status = "镜像已唤起 · 设备界面待人工核对"
          productionTiming[id]?.summary += " · Mac→镜像 \(elapsed) ms"
          Self.log.notice(
            "production_mirror_activated intent_id=\(id.uuidString, privacy: .private(mask: .hash)) receipt_to_activation_ms=\(elapsed)"
          )
        } else {
          productionTiming[id]?.status = "未能唤起镜像 · 可手动打开"
          Self.log.notice(
            "production_mirror_unconfirmed intent_id=\(id.uuidString, privacy: .private(mask: .hash))"
          )
        }
      }
    }
  }

  private func cancelFixtureDiagnostics() {
    mirrorGeneration = UUID()
    mirrorTask?.cancel()
    mirrorTask = nil
    if physicalResult == "验证中" { physicalResult = "测试已取消" }
  }

  private func reviewIsCurrent(_ id: UUID, generation active: UUID) -> Bool {
    guard !emergencyStop, active == generation,
      let review = inbox.reviews.first(where: { $0.intent.id == id })
    else { return false }
    return review.secondsRemaining(at: .now, now: .now) > 0
  }

  private func recordReviewReady(for id: UUID) {
    guard reviewIsCurrent(id, generation: generation) else { return }
    lastResult = "人工填报字段匹配"
    guard let activated = productionTiming[id]?.mirrorActivatedAt else { return }
    productionTiming[id]?.mirrorActivatedAt = nil
    productionTiming[id]?.summary += " · 镜像→人工核对 \(durationMs(activated.duration(to: .now))) ms"
  }

  private func durationMs(_ value: Duration) -> Int64 {
    let (seconds, attoseconds) = value.components
    return seconds * 1_000 + attoseconds / 1_000_000_000_000_000
  }

  private func loadMock() {
    guard let intent = try? Intent.simulation(market: mockMarket, horizon: mockHorizon) else {
      lastResult = "无法创建模拟意图"
      return
    }
    fixture = intent
    reviewed = false
    observedMarket = intent.symbol
    observedHorizon = intent.horizonMinutes
    observedDirection = intent.direction
    premium = intent.suggestedStake
    payout = intent.minimumPayout
    drift = "0"
    gates = Gates()
    modal = false
    preparationStart = .now
    latency = ""
    lastResult = "模拟意图已加载"
  }

  private func runMock(_ intent: Intent, confirm: Bool) {
    var observed = Review(intent: intent)
    observed.symbol = observedMarket
    observed.horizon = observedHorizon
    observed.direction = observedDirection
    observed.premium = premium
    observed.payout = payout
    observed.referenceDriftATR = drift
    observed.screen = modal ? .unexpectedModal : .review
    var activeGates = gates
    activeGates.localStop = emergencyStop
    do {
      if confirm {
        let result = try workflow.confirmSimulation(
          intent: intent, observed: observed, gates: activeGates, now: .now, outcome: outcome
        )
        lastResult = result.rawValue
        reviewed = false
        Self.log.info("simulation_result status=\(result.rawValue, privacy: .public)")
      } else {
        try workflow.review(intent: intent, observed: observed, gates: activeGates, now: .now)
        reviewed = true
        lastResult = "模拟参数核验通过 · 等待模拟确认"
        if let preparationStart {
          let elapsed = Int(Date.now.timeIntervalSince(preparationStart) * 1000)
          latency = "模拟准备（含人工操作） \(elapsed) ms"
        }
        NSSound.beep()
      }
    } catch {
      reviewed = false
      let code = (error as? Stop)?.rawValue ?? "unknown"
      lastResult = "已停止 · \(code)"
      Self.log.notice("simulation_stopped reason=\(code, privacy: .public)")
    }
  }
}

extension Mode {
  fileprivate var receivesProduction: Bool { self == .observe || self == .assisted }
}
