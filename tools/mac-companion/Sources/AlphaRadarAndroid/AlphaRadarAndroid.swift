import AndroidDevice
import AppKit
import ExecutorCloud
import ExecutorCore
import Foundation
import OSLog
import SwiftUI
import UniformTypeIdentifiers

@main
struct AlphaRadarAndroid: App {
  var body: some Scene {
    Window("Alpha Radar Android Executor", id: "executor") {
      Panel()
    }
    .defaultSize(width: 560, height: 540)
  }
}

private enum Mode: String, CaseIterable {
  case observe = "OBSERVE"
  case assisted = "ASSISTED"
  case auto = "AUTO"
}

private struct Panel: View {
  private static let log = Logger(
    subsystem: "com.alpha-radar.android-executor", category: "observation")
  @AppStorage("cloudOrigin") private var origin = ""
  @AppStorage("localStop") private var stopped = false
  @AppStorage("emulatorSerial") private var serial = "emulator-5554"
  @AppStorage("emulatorAVD") private var avd = "AlphaRadar-Android"
  @Environment(\.openURL) private var openURL
  @State private var mode: Mode = .observe
  @State private var cloudStatus = "未连接"
  @State private var deviceStatus = "检查中"
  @State private var lastResult = "等待有效意图"
  @State private var inbox = ProductionInbox()
  @State private var fingerprint = ""
  @State private var generation = UUID()
  @State private var evidence: ScreenEvidence?
  @State private var evidenceImport: OrderEvidenceImport?
  @State private var importing = false
  @State private var lastLedgerReview: LedgerReview?

  var body: some View {
    ScrollView {
      VStack(alignment: .leading, spacing: 12) {
        HStack {
          Text("Alpha Radar Android Executor").font(.title2.bold())
          Spacer()
          Button(stopped ? "解除本地急停" : "Emergency Stop") {
            stopped.toggle()
            refresh()
          }
          .buttonStyle(.borderedProminent)
          .tint(stopped ? .orange : .red)
        }
        LabeledContent("云端", value: cloudStatus)
        LabeledContent("模拟器", value: deviceStatus)
        Picker("模式", selection: $mode) {
          ForEach(Mode.allCases, id: \.self) { Text($0.rawValue).tag($0) }
        }.pickerStyle(.segmented)
        if mode == .auto {
          Text("AUTO 不可用 · 需要平台授权及独立执行验证").foregroundStyle(.secondary)
        } else {
          timeline
        }
        if let lastLedgerReview, lastLedgerReview.origin == origin {
          Link("回到 Ledger 核对 \(lastLedgerReview.label)", destination: lastLedgerReview.url)
        }
        LabeledContent("最近结果", value: lastResult)
        DisclosureGroup("连接设置") {
          TextField("Alpha Radar HTTPS 地址", text: $origin)
          TextField("ADB 模拟器序列号", text: $serial)
          TextField("AVD 名称", text: $avd)
          HStack {
            Button("读取或生成配对指纹") {
              do { fingerprint = try Cloud(origin: origin).fingerprint() } catch {
                lastResult = "无法读取本机配对。请检查地址或 Keychain 授权。"
              }
              refresh()
            }.disabled(origin.isEmpty)
            Button("重新连接") { refresh() }
          }
          if !fingerprint.isEmpty {
            Text(fingerprint).font(.caption.monospaced()).textSelection(.enabled)
          }
        }
      }
      .padding(20)
    }
    .frame(minWidth: 490, minHeight: 460)
    .onChange(of: origin) {
      fingerprint = ""
      lastLedgerReview = nil
      refresh()
    }
    .onChange(of: serial) { refresh() }
    .onChange(of: avd) { refresh() }
    .onChange(of: mode) {
      clearEvidence()
    }
    .onReceive(
      NSWorkspace.shared.notificationCenter.publisher(for: NSWorkspace.didWakeNotification)
    ) {
      _ in refresh()
    }
    .task(id: generation) { await pollCloud(generation) }
    .task(id: DeviceKey(serial: serial, avd: avd)) { await pollDevice() }
    .fileImporter(isPresented: $importing, allowedContentTypes: [.image]) { result in
      guard let request = evidenceImport, isCurrent(request), let file = try? result.get() else {
        return
      }
      Task {
        let value = try? await Task.detached { try ScreenEvidence.read(file) }.value
        guard isCurrent(request) else { return }
        evidence = value
        lastResult = value == nil ? "截图识别失败" : "已读取操作员提供的截图"
      }
    }
  }

  private struct DeviceKey: Equatable {
    let serial: String
    let avd: String
  }

  private struct LedgerReview {
    let origin: String
    let url: URL
    let label: String
  }

  private var timeline: some View {
    TimelineView(.periodic(from: .now, by: 0.5)) { clock in
      let active = inbox.reviews.filter { $0.secondsRemaining(at: .now, now: clock.date) > 0 }
      if !stopped,
        let review = active.first(where: { $0.intent.id == inbox.selectedID }) ?? active.first
      {
        if active.count > 1 {
          Picker(
            "可审阅意图",
            selection: Binding(
              get: { review.intent.id },
              set: {
                inbox.select($0)
                clearEvidence()
              }
            )
          ) {
            ForEach(active, id: \.intent.id) { row in
              Text(
                "\(row.intent.symbol.rawValue) · \(row.intent.horizonMinutes.rawValue)m · \(row.intent.id.uuidString.prefix(8))"
              )
              .tag(row.intent.id)
            }
          }
        }
        intentPanel(review, now: clock.date)
      } else {
        Text(stopped ? "本地已急停" : "暂无有效意图").foregroundStyle(.secondary)
      }
    }
  }

  private func intentPanel(_ review: ActiveProductionReview, now: Date) -> some View {
    let intent = review.intent
    return GroupBox("冻结条款") {
      VStack(alignment: .leading, spacing: 6) {
        Text(
          "\(intent.symbol.rawValue) · \(intent.horizonMinutes.rawValue) 分钟 · \(intent.direction.rawValue.uppercased())"
        )
        .font(.headline)
        Text("保费 \(intent.suggestedStake) USDT · 最低总支付 \(intent.minimumPayout)×")
        Text(
          "余 \(Int(ceil(review.secondsRemaining(at: .now, now: now)))) 秒 · 意图 \(intent.id.uuidString)"
        )
        .font(.caption.monospacedDigit()).textSelection(.enabled)
        Text("信号 \(intent.eventSignalId.uuidString)").font(.caption).textSelection(.enabled)
        if mode == .assisted {
          HStack {
            Button("复制保费") {
              guard isAvailable(intent) else { return }
              NSPasteboard.general.clearContents()
              if NSPasteboard.general.setString(intent.suggestedStake, forType: .string) {
                lastResult = "已复制此意图的冻结保费"
              }
            }
            Button("导入已脱敏的合约截图") {
              guard !importing, isAvailable(intent) else { return }
              inbox.select(intent.id)
              evidence = nil
              evidenceImport = OrderEvidenceImport(intent: intent)
              importing = true
            }
          }
          if let evidence, let evidenceImport, evidenceImport.matches(review, at: .now, now: now) {
            Text(evidenceSummary(evidence, intent: intent)).font(.caption)
          }
        }
        let ledgerOrigin = origin
        if let cloud = try? Cloud(origin: ledgerOrigin), let url = cloud.ledgerURL(for: intent.id) {
          Button("在 Real Bet Ledger 人工复核") {
            guard origin == ledgerOrigin, isAvailable(intent) else { return }
            let label =
              "\(intent.symbol.rawValue) · \(intent.horizonMinutes.rawValue)m · \(intent.id.uuidString.prefix(8))"
            lastLedgerReview = LedgerReview(origin: ledgerOrigin, url: url, label: label)
            openURL(url)
          }
          .buttonStyle(.link)
        }
      }
      .frame(maxWidth: .infinity, alignment: .leading)
    }
  }

  private func evidenceSummary(_ value: ScreenEvidence, intent: Intent) -> String {
    func number(_ value: Decimal?) -> String {
      value.map { NSDecimalNumber(decimal: $0).stringValue } ?? "未知"
    }
    let market = value.market?.rawValue ?? "未知"
    let candle = value.candleMinutes.map(String.init) ?? "未知"
    let duration = value.duration.map { String($0.rawValue) } ?? "未知"
    let direction = value.direction?.rawValue.uppercased() ?? "未知"
    let stage: String
    switch value.stage {
    case .confirmation: stage = "订单确认页 · 请在 Ledger 复核现价偏移"
    case .result: stage = "订单结果页 · 请在 Ledger 核对订单记录"
    case .form: stage = "合约表单 · 请导入订单确认页进行比对"
    case .unknown: stage = "无法确认截图页面"
    }
    var checks = ""
    if value.stage == .confirmation {
      let fields: [(ScreenEvidence.Field, String)] = [
        (.market, "市场"), (.duration, "期限"), (.direction, "方向"), (.premium, "保费"),
        (.payout, "总支付"),
      ]
      checks =
        "\n"
        + fields.map { field, label in
          let status: String
          switch value.check(field, against: intent) {
          case .matches: status = field == .payout ? "达到下限" : "相符"
          case .missing: status = "未知"
          case .differs: status = "不符"
          case .belowMinimum: status = "低于下限"
          }
          return "\(label) \(status)"
        }.joined(separator: " · ")
    }
    return """
      \(stage) · 导入于 \(value.observedAt.formatted(date: .omitted, time: .standard))
      \(market) · K线 \(candle) 分钟 · 合约 \(duration) 分钟 · \(direction)
      保费 \(number(value.premium)) USDT · 显示支付率 \(number(value.displayedPayout))% · 总支付 \(number(value.totalPayout))×\(checks)
      """
  }

  private func isCurrent(_ request: OrderEvidenceImport) -> Bool {
    mode == .assisted && !stopped && evidenceImport == request
      && request.matches(inbox.active, at: .now, now: .now)
  }

  private func isAvailable(_ intent: Intent) -> Bool {
    let instant = ContinuousClock.now
    let now = Date.now
    return !stopped
      && inbox.reviews.contains {
        $0.intent == intent && $0.secondsRemaining(at: instant, now: now) > 0
      }
  }

  private func clearEvidence() {
    evidence = nil
    evidenceImport = nil
  }

  private func refresh() {
    inbox.clear()
    clearEvidence()
    cloudStatus = stopped ? "本地已急停" : "连接中"
    generation = UUID()
  }

  @MainActor private func pollDevice() async {
    let configured = DeviceKey(serial: serial, avd: avd)
    while !Task.isCancelled {
      let screen = try? await Task.detached {
        try AndroidDevice(
          serial: configured.serial, avd: configured.avd,
          sdk: AndroidDevice.defaultSDK
        ).screen()
      }.value
      guard !Task.isCancelled, configured == DeviceKey(serial: serial, avd: avd) else { return }
      deviceStatus = screen.map { "已连接 · \($0.rawValue)" } ?? "设备或界面待确认"
      try? await Task.sleep(for: .seconds(3))
    }
  }

  @MainActor private func pollCloud(_ run: UUID) async {
    guard !stopped, !origin.isEmpty else {
      cloudStatus = stopped ? "本地已急停" : "未连接"
      return
    }
    while !Task.isCancelled, !stopped {
      do {
        let started = ContinuousClock.now
        let data = try await Cloud(origin: origin).observeBatch()
        guard run == generation, !Task.isCancelled, !stopped else { return }
        guard data.supportsBatch else {
          inbox.clear()
          clearEvidence()
          cloudStatus =
            data.status == .stopped
            ? "服务器已停止 · 旧版观察接口" : "已认证 · 等待多意图接口"
          try await Task.sleep(for: .seconds(3))
          continue
        }
        let received = ContinuousClock.now
        let fresh = try inbox.accept(
          data, receivedAt: .now, instant: received,
          roundTrip: started.duration(to: received))
        cloudStatus = data.status == .stopped ? "服务器已停止" : "已连接"
        if let evidenceImport, !isCurrent(evidenceImport) {
          clearEvidence()
        }
        if !fresh.isEmpty {
          lastResult = "收到 \(fresh.count) 条有效意图"
          NSSound.beep()
          for row in fresh {
            let milliseconds = Int(row.receivedAt.timeIntervalSince(row.intent.createdAt) * 1000)
            Self.log.info(
              "intent_received intent=\(row.intent.id.uuidString, privacy: .private(mask: .hash)) intent_to_device_ms=\(milliseconds)"
            )
          }
          let device = try? AndroidDevice(serial: serial, avd: avd, sdk: AndroidDevice.defaultSDK)
          let windowPID = try? await Task.detached { try device?.windowProcessID() }.value
          guard run == generation, !Task.isCancelled, !stopped else { return }
          if fresh.contains(where: { $0.secondsRemaining(at: .now, now: .now) > 0 }) {
            if let windowPID, let emulator = NSRunningApplication(processIdentifier: windowPID),
              emulator.activate()
            {
              lastResult = "已提醒并激活模拟器 · \(fresh.count) 条意图"
            } else {
              lastResult = "提醒已发 · 模拟器窗口未找到"
            }
          }
        }
      } catch {
        guard run == generation, !Task.isCancelled, !stopped else { return }
        inbox.clear()
        clearEvidence()
        cloudStatus = "不可用 · 检查配对及连接"
      }
      try? await Task.sleep(for: .seconds(3))
    }
  }

}
