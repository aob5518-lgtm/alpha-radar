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
  @State private var ledgerURL: URL?
  @State private var productionActivation: Task<Void, Never>?
  @State private var activationStatus = ""
  @State private var mirrorActivatedAt: ContinuousClock.Instant?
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
    .onChange(of: cloudOrigin) {
      ledgerURL = nil
      if mode.receivesProduction { reset() }
    }
    .onReceive(
      NSWorkspace.shared.notificationCenter.publisher(for: NSWorkspace.willSleepNotification)
    ) { _ in
      reset()
    }
    .onDisappear { reset() }
    .task(id: inbox.active?.expiresAt) {
      guard let review = inbox.active else { return }
      do {
        try await ContinuousClock().sleep(until: review.expiresAt)
      } catch {
        return
      }
      guard inbox.active?.expiresAt == review.expiresAt, !Task.isCancelled else { return }
      clearProduction("意图已过期")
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
            let first = try inbox.accept(
              value, receivedAt: .now, instant: received, roundTrip: sent.duration(to: received))
            connection = value.status == .stopped ? "服务器已停止" : "已连接"
            if let first {
              ledgerURL = cloud.ledgerURL(for: first.intent.id)
              receiveProduction(first, generation: active)
            } else if inbox.active == nil {
              clearProduction(value.status == .stopped ? "服务器已停止" : nil)
            }
          } catch Stop.expired {
            guard active == generation, !Task.isCancelled else { return }
            connection = "已连接"
            clearProduction("意图已过期")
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
          if let review = inbox.active, !emergencyStop,
            case let remaining = review.secondsRemaining(at: .now, now: max(context.date, .now)),
            remaining > 0
          {
            VStack(alignment: .leading, spacing: 8) {
              intentSummary(review.intent, remaining: Int(remaining.rounded(.up)))
              Text("意图 \(review.intent.id.uuidString.lowercased())")
                .font(.caption.monospaced()).textSelection(.enabled)
              if mode == .assisted {
                ManualOrderReview(intent: review.intent) {
                  recordReviewReady(for: review.intent.id)
                }
                .id(review.intent.id)
              } else {
                Text("选择 ASSISTED 可填报和核对真机观察。").font(.caption)
              }
            }
          } else {
            Text("等待可审阅的生产信号").foregroundStyle(.secondary)
          }
        }
        if !activationStatus.isEmpty { Text(activationStatus).font(.caption) }
        if let ledgerURL {
          Link("打开原意图和人工台账", destination: ledgerURL)
          Text("记录实际订单前核对市场。市场不符时须单独对账。")
            .font(.caption).foregroundStyle(.secondary)
        }
        DisclosureGroup("设备配对") { pairingControls }
      }
      .padding(8)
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
            ledgerURL = nil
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
        "\(intent.symbol.rawValue) · \(intent.horizonMinutes.rawValue)m · \(intent.direction.rawValue.uppercased())"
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
    productionActivation?.cancel()
    productionActivation = nil
    mirrorActivatedAt = nil
    activationStatus = ""
    if let result, lastResult != result { lastResult = result }
  }

  private func receiveProduction(_ review: ActiveProductionReview, generation active: UUID) {
    productionActivation?.cancel()
    cancelFixtureDiagnostics()
    mirrorActivatedAt = nil
    let id = review.intent.id
    let signalToIntent = Int(
      review.intent.createdAt.timeIntervalSince(review.intent.generatedAt) * 1_000)
    let wallReceipt = review.receivedAt.timeIntervalSince(review.intent.createdAt)
    let receipt = wallReceipt >= 0 ? "\(Int(wallReceipt * 1_000)) ms" : "时钟未同步"
    latency = "信号→意图 \(signalToIntent) ms · 意图→Mac \(receipt)"
    lastResult = "已收到生产意图"
    activationStatus = "正在唤起已有镜像窗口"
    NSSound.beep()
    productionActivation = Task { @MainActor in
      guard !Task.isCancelled, reviewIsCurrent(id, generation: active) else { return }
      do {
        _ = try await NativeMirroring.activate()
        guard !Task.isCancelled, reviewIsCurrent(id, generation: active) else { return }
        let activated = ContinuousClock.now
        mirrorActivatedAt = activated
        activationStatus = "镜像已唤起 · 设备界面待人工核对"
        latency += " · Mac→镜像 \(durationMs(review.receivedInstant.duration(to: activated))) ms"
      } catch {
        guard !Task.isCancelled, reviewIsCurrent(id, generation: active) else { return }
        activationStatus = "未能唤起镜像 · 可查看意图并手动打开镜像"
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
    guard !emergencyStop, active == generation, let review = inbox.active, review.intent.id == id
    else { return false }
    return review.secondsRemaining(at: .now, now: .now) > 0
  }

  private func recordReviewReady(for id: UUID) {
    guard reviewIsCurrent(id, generation: generation) else { return }
    lastResult = "人工填报字段匹配"
    guard let activated = mirrorActivatedAt else { return }
    mirrorActivatedAt = nil
    latency += " · 镜像→人工核对 \(durationMs(activated.duration(to: .now))) ms"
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
