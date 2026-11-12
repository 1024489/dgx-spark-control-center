import Foundation
import SwiftUI
import Combine
import AppKit
import SparkCore

struct NodeReading: Identifiable {
    let id: String
    var sample: DeviceSample?
    var receivedAt: Date?
    var cpuPercent: Double?
    var error: String?
}

@MainActor
final class AppStore: ObservableObject {
    @Published var config = ConnectionConfig()
    @Published var readings: [String: NodeReading] = [:]
    @Published var refreshing = false
    @Published var message: String?
    private let directory: URL
    var connectionURL: URL { directory.appendingPathComponent("connections.local.json") }

    init() {
        directory = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0].appendingPathComponent("SparkManager", isDirectory: true)
        do {
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            if FileManager.default.fileExists(atPath: connectionURL.path) { config = try ConnectionConfig.decode(Data(contentsOf: connectionURL)) }
        } catch { message = "连接配置未能读取：" + error.localizedDescription }
    }

    func save(_ proposed: ConnectionConfig) throws {
        let data = try proposed.encoded()
        try data.write(to: connectionURL, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: connectionURL.path)
        let unchanged = proposed.unchangedNodeIDs(comparedTo: config)
        config = proposed
        readings = readings.filter { id, _ in unchanged.contains(id) }
        message = nil
    }

    func importConfig() {
        let panel = NSOpenPanel(); panel.allowedContentTypes = [.json]; panel.canChooseDirectories = false
        guard panel.runModal() == .OK, let url = panel.url else { return }
        do { try save(ConnectionConfig.decode(Data(contentsOf: url))) }
        catch { message = "导入失败：" + error.localizedDescription }
    }

    func refresh() async {
        guard !refreshing else { return }
        refreshing = true; defer { refreshing = false }
        let nodes = config.nodes
        do {
            guard let url = Bundle.main.url(forResource: "readonly_probe", withExtension: "py") else { throw ValidationError("应用缺少只读探针资源，请重新打包") }
            let program = try String(contentsOf: url, encoding: .utf8)
            await withTaskGroup(of: (String, DeviceSample?, String?).self) { group in
                for node in nodes {
                    group.addTask {
                        do { return (node.id, try await ReadOnlySampler.sample(node: node, program: program), nil) }
                        catch { return (node.id, nil, error.localizedDescription) }
                    }
                }
                for await (id, sample, error) in group {
                    // 编辑连接期间返回的旧样本不能覆盖新目标。
                    guard config.nodes.first(where: { $0.id == id }) == nodes.first(where: { $0.id == id }) else { continue }
                    let previous = readings[id]?.sample?.cpuPoint
                    let rate = sample?.cpuPoint.flatMap { CPURate.percent(previous: previous, current: $0) }
                    readings[id] = NodeReading(id: id, sample: sample, receivedAt: sample == nil ? readings[id]?.receivedAt : Date(), cpuPercent: rate, error: error)
                }
            }
        } catch { message = error.localizedDescription }
    }
}
