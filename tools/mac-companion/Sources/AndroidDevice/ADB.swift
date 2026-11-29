import Foundation

public enum DeviceError: Error {
  case invalidIdentity, disconnected, changedDevice, unsupportedScreen, commandFailed, timeout
  case searchNotFound, searchNotFocused
}

public struct AndroidDevice: Sendable {
  public enum Screen: String, Sendable {
    case exchange = "Binance · 等待人工核对"
    case settings = "Android 设置"
    case other = "其他界面"
  }

  public let serial: String
  public let avd: String
  private let adb: URL

  public init(serial: String, avd: String, sdk: URL) throws {
    guard serial.wholeMatch(of: /emulator-[0-9]{4,5}/) != nil,
      avd.wholeMatch(of: /[A-Za-z0-9_.-]{1,80}/) != nil
    else { throw DeviceError.invalidIdentity }
    self.serial = serial
    self.avd = avd
    adb = sdk.appending(path: "platform-tools/adb")
  }

  public static var defaultSDK: URL {
    URL.homeDirectory.appending(path: "Library/Android/sdk")
  }

  public func screen() throws -> Screen {
    let id = try bind()
    let package = try foreground(id)
    try check(id)
    switch package {
    case "com.binance.dev": return .exchange
    case "com.android.settings": return .settings
    default: return .other
    }
  }

  public func windowProcessID() throws -> Int32 {
    let id = try bind()
    guard let port = Int(serial.dropFirst("emulator-".count)), (5554...65534).contains(port),
      port.isMultiple(of: 2)
    else { throw DeviceError.invalidIdentity }
    let data = try run(
      URL(fileURLWithPath: "/usr/sbin/lsof"),
      ["-nP", "-a", "-iTCP:\(port)", "-sTCP:LISTEN", "-FpPn"],
      limit: 16_384)
    let fields = String(decoding: data, as: UTF8.self).split(whereSeparator: \.isNewline)
    let names = fields.filter { $0.hasPrefix("n") }
    guard !names.isEmpty,
      names.allSatisfy({
        $0 == "n127.0.0.1:\(port)" || $0 == "n[::1]:\(port)"
      }), let pid = fields.compactMap({ $0.hasPrefix("p") ? Int32($0.dropFirst()) : nil }).only
    else { throw DeviceError.changedDevice }
    let information = try run(
      URL(fileURLWithPath: "/bin/ps"), ["-p", String(pid), "-o", "command="], limit: 16_384)
    let command = String(decoding: information, as: UTF8.self)
    let expectedBinary = adb.deletingLastPathComponent().deletingLastPathComponent()
      .appending(path: "emulator/qemu/darwin-aarch64/qemu-system-aarch64")
    let arguments = command.split(whereSeparator: \.isWhitespace)
    guard command.hasPrefix(expectedBinary.path + " "),
      let avdFlag = arguments.firstIndex(of: "-avd"), arguments.indices.contains(avdFlag + 1),
      arguments[avdFlag + 1] == avd
    else { throw DeviceError.changedDevice }
    try check(id)
    return pid
  }

  public func verifySettingsInput() throws -> String {
    let id = try bind()
    _ = try target(
      id,
      [
        "shell", "am", "start", "-W", "--activity-clear-top", "-a", "android.settings.SETTINGS",
      ])
    for _ in 0..<8 {
      if (try? foreground(id)) == "com.android.settings" { break }
      Thread.sleep(forTimeInterval: 0.15)
    }
    let settings = try settingsHierarchy(id)
    guard
      let search = try? settings.uniqueNode(
        ids: [
          "com.android.settings:id/search_action_bar",
          "com.google.android.settings.intelligence:id/open_search_view_edit_text",
        ], labels: ["Search settings", "搜索设置", "搜索"], enabledOnly: true)
    else { throw DeviceError.searchNotFound }
    try requireSettings(id)
    _ = try target(id, ["shell", "input", "tap", String(search.x), String(search.y)])
    let ready = try settingsHierarchy(id)
    guard ready.nodes.contains(where: { $0.kind == "android.widget.EditText" && $0.focused })
    else { throw DeviceError.searchNotFocused }
    try requireSettings(id)
    _ = try target(id, ["shell", "input", "text", "ARDeviceCheck"])
    let readback = try settingsHierarchy(id)
    let typed = readback.nodes.contains {
      $0.kind == "android.widget.EditText" && $0.focused && $0.text == "ARDeviceCheck"
    }
    try requireSettings(id)
    let png = try target(id, ["exec-out", "screencap", "-p"], limit: 12 * 1024 * 1024)
    try requireSettings(id)
    guard png.starts(with: [137, 80, 78, 71, 13, 10, 26, 10]), png.count > 24
    else { throw DeviceError.commandFailed }
    let width = png[16..<20].reduce(0) { ($0 << 8) | Int($1) }
    let height = png[20..<24].reduce(0) { ($0 << 8) | Int($1) }
    guard width > 0, height > 0 else { throw DeviceError.commandFailed }
    let textResult = typed ? "文字读回通过" : "文字读回未验证"
    return "Settings 搜索点击及焦点读回通过，\(textResult)，截图 \(width) × \(height)"
  }

  private func requireSettings(_ id: String) throws {
    let app = try foreground(id)
    guard app == "com.android.settings" || app == "com.google.android.settings.intelligence"
    else { throw DeviceError.unsupportedScreen }
    try check(id)
  }

  private func settingsHierarchy(_ id: String) throws -> Hierarchy {
    try requireSettings(id)
    let dumpPath = "/data/local/tmp/ar-settings-\(UUID().uuidString).xml"
    defer {
      _ = try? target(id, ["shell", "rm", "-f", dumpPath])
    }
    _ = try target(id, ["shell", "uiautomator", "dump", dumpPath])
    try requireSettings(id)
    let data = try target(id, ["exec-out", "cat", dumpPath])
    try requireSettings(id)
    return try Hierarchy(data: data)
  }

  private func foreground(_ id: String) throws -> String {
    let data = try target(id, ["shell", "dumpsys", "activity", "activities"])
    let lines = String(decoding: data, as: UTF8.self).split(separator: "\n")
    let matches = lines.compactMap {
      $0.firstMatch(of: /topResumedActivity=ActivityRecord\{\S+ u0 ([A-Za-z0-9_.]+)\//)
    }
    guard matches.count == 1, let match = matches.first else { throw DeviceError.unsupportedScreen }
    return String(match.1)
  }

  private func target(_ id: String, _ args: [String], limit: Int = 2 * 1024 * 1024) throws -> Data {
    try command(["-t", id] + args, limit: limit)
  }

  private func bind() throws -> String {
    let data = try command(["devices", "-l"])
    let id = try Self.transport(in: String(decoding: data, as: UTF8.self), serial: serial)
    try check(id)
    return id
  }

  private func check(_ id: String) throws {
    let data = try target(id, ["emu", "avd", "name"])
    guard
      String(decoding: data, as: UTF8.self).split(whereSeparator: \.isNewline)
        == [Substring(avd), "OK"]
    else { throw DeviceError.changedDevice }
  }

  package static func transport(in data: String, serial: String) throws -> String {
    let rows = data.split(whereSeparator: \.isNewline).map {
      $0.split(whereSeparator: \.isWhitespace)
    }
    .filter { $0.first == Substring(serial) }
    guard rows.count == 1, let row = rows.first, row.count >= 3, row[1] == "device",
      let value = row.compactMap({ $0.wholeMatch(of: /transport_id:([0-9]+)/)?.1 }).only
    else { throw DeviceError.disconnected }
    return String(value)
  }

  private func command(_ args: [String], limit: Int = 2 * 1024 * 1024) throws -> Data {
    try run(adb, ["-H", "127.0.0.1", "-P", "5037"] + args, limit: limit)
  }

  private func run(_ binary: URL, _ args: [String], limit: Int) throws -> Data {
    guard FileManager.default.isExecutableFile(atPath: binary.path) else {
      throw DeviceError.disconnected
    }
    let output = Pipe()
    let process = Process()
    process.executableURL = binary
    process.arguments = args
    var environment = ProcessInfo.processInfo.environment
    for key in [
      "ADB_SERVER_SOCKET", "ADB_LOCAL_TRANSPORT_MAX_PORT", "ANDROID_ADB_SERVER_ADDRESS",
      "ANDROID_ADB_SERVER_PORT", "ANDROID_SERIAL",
    ] {
      environment.removeValue(forKey: key)
    }
    process.environment = environment
    process.standardOutput = output
    process.standardError = FileHandle.nullDevice
    process.standardInput = FileHandle.nullDevice
    let timeout = DispatchWorkItem {
      if process.isRunning { process.terminate() }
    }
    try process.run()
    DispatchQueue.global().asyncAfter(deadline: .now() + 8, execute: timeout)
    defer { timeout.cancel() }
    let reader = output.fileHandleForReading
    var data = Data()
    while let chunk = try reader.read(upToCount: 32_768), !chunk.isEmpty {
      guard data.count + chunk.count <= limit else {
        if process.isRunning { process.terminate() }
        throw DeviceError.commandFailed
      }
      data.append(chunk)
    }
    process.waitUntilExit()
    guard process.terminationReason == .exit else { throw DeviceError.timeout }
    guard process.terminationStatus == 0 else { throw DeviceError.commandFailed }
    return data
  }
}

package struct Hierarchy {
  struct Node {
    let id: String
    let text: String
    let label: String
    let kind: String
    let focused: Bool
    let enabled: Bool
    let bounds: String
  }

  private final class Reader: NSObject, XMLParserDelegate {
    var nodes: [Node] = []
    func parser(
      _ parser: XMLParser, didStartElement elementName: String, namespaceURI: String?,
      qualifiedName: String?, attributes: [String: String]
    ) {
      guard elementName == "node" else { return }
      guard
        attributes["package"] == "com.android.settings"
          || attributes["package"] == "com.google.android.settings.intelligence"
      else {
        // The Android system bars and keyboard are outside the fixture.
        return
      }
      nodes.append(
        Node(
          id: attributes["resource-id"] ?? "", text: attributes["text"] ?? "",
          label: attributes["content-desc"] ?? "", kind: attributes["class"] ?? "",
          focused: attributes["focused"] == "true", enabled: attributes["enabled"] == "true",
          bounds: attributes["bounds"] ?? ""))
    }
  }

  let nodes: [Node]

  package init(data: Data) throws {
    let delegate = Reader()
    let parser = XMLParser(data: data)
    parser.shouldResolveExternalEntities = false
    parser.delegate = delegate
    guard parser.parse(), !delegate.nodes.isEmpty else { throw DeviceError.unsupportedScreen }
    nodes = delegate.nodes
  }

  package func uniqueNode(ids: Set<String>, labels: Set<String>, enabledOnly: Bool) throws -> (
    x: Int, y: Int
  ) {
    let eligible = nodes.filter { !enabledOnly || $0.enabled }
    let exact = eligible.filter { ids.contains($0.id) }
    let matches =
      exact.isEmpty
      ? eligible.filter { labels.contains($0.text) || labels.contains($0.label) } : exact
    let points = Set(
      matches.compactMap { node -> [Int]? in
        guard
          let match = node.bounds.wholeMatch(
            of: /\[([0-9]{1,5}),([0-9]{1,5})\]\[([0-9]{1,5}),([0-9]{1,5})\]/),
          let x1 = Int(match.1), let y1 = Int(match.2), let x2 = Int(match.3),
          let y2 = Int(match.4),
          x1 < x2, y1 < y2
        else { return nil }
        return [(x1 + x2) / 2, (y1 + y2) / 2]
      })
    guard let point = points.only else { throw DeviceError.unsupportedScreen }
    return (point[0], point[1])
  }
}

extension Collection {
  fileprivate var only: Element? { count == 1 ? first : nil }
}
