// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "SparkManager",
    platforms: [.macOS(.v14)],
    products: [.library(name: "SparkCore", targets: ["SparkCore"]), .executable(name: "SparkManager", targets: ["SparkManager"]), .executable(name: "SparkCoreChecks", targets: ["SparkCoreChecks"])],
    targets: [.target(name: "SparkCore"), .executableTarget(name: "SparkManager", dependencies: ["SparkCore"]), .executableTarget(name: "SparkCoreChecks", dependencies: ["SparkCore"], path: "Checks")]
)
