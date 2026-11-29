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
  @State private var mode: Mode = .observe
  @State private var cloudStatus = "未连接"
  @State private var deviceStatus = "检查中"
  @State private var lastResult = "等待有效意图"
  @State private var inbox = ProductionInbox()
  @State private var fingerprint = ""
  @State private var generation = UUID()
  @State private var evidence: ScreenEvidence?
  @State private var evidenceID: UUID?
  @State private var importing = false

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
      refresh()
    }
    .onChange(of: serial) { refresh() }
    .onChange(of: avd) { refresh() }
    .onChange(of: mode) {
      evidence = nil
      evidenceID = nil
    }
    .onReceive(
      NSWorkspace.shared.notificationCenter.publisher(for: NSWorkspace.didWakeNotification)
    ) {
      _ in refresh()
    }
    .task(id: generation) { await pollCloud(generation) }
    .task(id: DeviceKey(serial: serial, avd: avd)) { await pollDevice() }
    .fileImporter(isPresented: $importing, allowedContentTypes: [.image]) { result in
      let selected = inbox.active?.intent.id
      evidence = nil
      evidenceID = nil
      guard mode == .assisted, !stopped, let selected, let file = try? result.get() else { return }
      let run = generation
      Task {
        let value = try? await Task.detached { try ScreenEvidence.read(file) }.value
        guard run == generation, !stopped, mode == .assisted, inbox.active?.intent.id == selected,
          let active = inbox.active, active.secondsRemaining(at: .now, now: .now) > 0
        else { return }
        evidence = value
        evidenceID = value == nil ? nil : selected
        lastResult = value == nil ? "截图识别失败" : "已读取操作员提供的截图"
      }
    }
  }

  private struct DeviceKey: Equatable {
    let serial: String
    let avd: String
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
                evidence = nil
                evidenceID = nil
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
          Button("导入已脱敏的合约截图") { importing = true }
          if let evidence, evidenceID == intent.id {
            Text(evidenceSummary(evidence, intent: intent)).font(.caption)
          }
        }
        if let cloud = try? Cloud(origin: origin), let url = cloud.ledgerURL(for: intent.id) {
          Link("在 Real Bet Ledger 人工复核", destination: url)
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
    let match =
      value.market == intent.symbol && value.duration == intent.horizonMinutes
      && value.direction == intent.direction
      && value.premium == Decimal(string: intent.suggestedStake)
      && value.totalPayout.flatMap { multiple in
        Decimal(string: intent.minimumPayout).map { multiple >= $0 }
      } == true
    let headline = match ? "截图字段与意图相符 · 现价偏移仍需 Ledger 复核" : "截图字段缺失或不匹配"
    return """
      \(headline)
      \(value.stage.rawValue) · \(value.observedAt.formatted(date: .omitted, time: .standard))
      \(market) · K线 \(candle) 分钟 · 合约 \(duration) 分钟 · \(direction)
      保费 \(number(value.premium)) USDT · 显示支付率 \(number(value.displayedPayout))% · 总支付 \(number(value.totalPayout))×
      """
  }

  private func refresh() {
    inbox.clear()
    evidence = nil
    evidenceID = nil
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
        if evidenceID != inbox.active?.intent.id {
          evidence = nil
          evidenceID = nil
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
        evidence = nil
        evidenceID = nil
        cloudStatus = "不可用 · 检查配对及连接"
      }
      try? await Task.sleep(for: .seconds(3))
    }
  }

}
