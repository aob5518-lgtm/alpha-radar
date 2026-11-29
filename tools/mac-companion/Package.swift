// swift-tools-version: 6.0
import PackageDescription

let package = Package(
  name: "AlphaRadarMac",
  platforms: [.macOS(.v15)],
  products: [.executable(name: "AlphaRadarMac", targets: ["AlphaRadarMac"])],
  targets: [
    .target(name: "ExecutorCore"),
    .target(name: "ExecutorCloud", dependencies: ["ExecutorCore"]),
    .target(name: "AndroidDevice", dependencies: ["ExecutorCore"]),
    .executableTarget(name: "AlphaRadarMac", dependencies: ["ExecutorCore", "ExecutorCloud"]),
    .executableTarget(
      name: "AlphaRadarAndroid", dependencies: ["ExecutorCore", "ExecutorCloud", "AndroidDevice"]),
    .executableTarget(
      name: "AndroidExecutorChecks", dependencies: ["AndroidDevice", "ExecutorCore"],
      path: "Tests/AndroidExecutorChecks"),
    .executableTarget(
      name: "ExecutorCoreChecks", dependencies: ["ExecutorCore"], path: "Tests/ExecutorCoreTests"),
    .executableTarget(name: "MirroringProbe", dependencies: ["ExecutorCore"]),
  ]
)
