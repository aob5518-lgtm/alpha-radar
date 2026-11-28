import ExecutorCore
import SwiftUI

struct ManualOrderReview: View {
  let intent: Intent
  let onMatch: () -> Void

  private struct Fields: Equatable {
    var screen: OrderScreen = .unknown
    var market: Market?
    var horizon: Horizon?
    var direction: Direction?
    var premium = ""
    var payoutPercent = ""
    var payoutMultiple = ""
  }

  @State private var fields = Fields()
  @State private var observation: OrderObservation?

  var body: some View {
    VStack(alignment: .leading, spacing: 8) {
      Divider()
      Text("手动记录在手机上看到的字段。缺少明确值时留空。")
        .font(.caption).foregroundStyle(.secondary)
      Picker("界面状态", selection: $fields.screen) {
        ForEach(OrderScreen.allCases, id: \.self) { Text($0.label).tag($0) }
      }
      if fields.screen == .review {
        HStack {
          Picker("市场", selection: $fields.market) {
            Text("未知").tag(nil as Market?)
            ForEach(Market.allCases, id: \.self) { Text($0.rawValue).tag(Optional($0)) }
          }
          Picker("合约期限", selection: $fields.horizon) {
            Text("未知").tag(nil as Horizon?)
            ForEach(Horizon.allCases, id: \.self) { Text("\($0.rawValue) 分钟").tag(Optional($0)) }
          }
          Picker("方向", selection: $fields.direction) {
            Text("未知").tag(nil as Direction?)
            ForEach(Direction.allCases, id: \.self) {
              Text($0 == .higher ? "上涨" : "下跌").tag(Optional($0))
            }
          }
        }
        HStack {
          TextField("保费 (USDT)", text: $fields.premium)
          TextField("支付率 (%)", text: $fields.payoutPercent)
          TextField("已确认总赔付倍数", text: $fields.payoutMultiple)
        }
        Text("合约期限取下方「时间单位」。若界面只显示支付率，总赔付倍数留空。")
          .font(.caption).foregroundStyle(.secondary)
        Button("核对填报字段", action: compare)
        if let observation {
          let comparison = observation.compare(to: intent, now: .now)
          HStack {
            verdict("市场", comparison.market)
            verdict("期限", comparison.horizon)
            verdict("方向", comparison.direction)
            verdict("保费", comparison.premium)
            verdict("赔付", comparison.payout)
          }
          Text("人工观察时间 \(observation.observedAt.formatted(date: .omitted, time: .standard))")
            .font(.caption).foregroundStyle(.secondary)
          if comparison.market == .mismatch {
            Text("市场不符，须单独对账。").font(.caption).foregroundStyle(.red)
          }
        }
      } else {
        Text(fields.screen == .unknown ? "界面未知，等待人工识别。" : "字段核对需要实际订单确认页。")
          .font(.caption).foregroundStyle(.secondary)
      }
    }
    .onChange(of: fields) { observation = nil }
    .onChange(of: fields.screen) { _, screen in fields = Fields(screen: screen) }
  }

  private func compare() {
    let report = OrderObservation.operatorReport(
      intentID: intent.id, screen: fields.screen, market: fields.market, horizon: fields.horizon,
      direction: fields.direction, premium: fields.premium,
      displayedPayoutPercent: fields.payoutPercent,
      payoutMultiple: fields.payoutMultiple, observedAt: .now)
    observation = report
    if report.compare(to: intent, now: .now).fieldsMatch { onMatch() }
  }

  private func verdict(_ field: String, _ status: OrderObservation.Comparison.Status) -> some View {
    let label: String
    let color: Color
    switch status {
    case .unknown: (label, color) = ("未知", .secondary)
    case .matches: (label, color) = ("符合", .primary)
    case .mismatch: (label, color) = ("不符", .red)
    }
    return Text("\(field) \(label)").font(.caption).foregroundStyle(color)
  }
}

extension OrderScreen {
  fileprivate var label: String {
    switch self {
    case .unknown: "未知"
    case .futuresMenu: "合约菜单"
    case .eventContracts: "事件合约主界面"
    case .marketSelection: "市场选择"
    case .durationSelection: "期限选择"
    case .amountEntry: "保费填写"
    case .directionSelection: "方向选择"
    case .review: "订单确认"
    case .result: "订单结果"
    case .unexpectedDialog: "意外弹窗"
    case .authentication: "身份验证"
    }
  }
}
