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
    @Published var capabilities: ControllerCapabilities?
    @Published var modes: [ModeRevision] = []
    @Published var tasks: [ManagedTask] = []
    @Published var serviceCatalog: ServiceCatalog?
    @Published var controlError: String?
    @Published var controlRefreshing = false
    @Published private(set) var controlGeneration = UUID()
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
        let previousController = config.nodes.first { $0.id == config.controllerNodeId }
        let nextController = proposed.nodes.first { $0.id == proposed.controllerNodeId }
        if previousController != nextController {
            controlGeneration = UUID(); capabilities = nil; modes = []; tasks = []; serviceCatalog = nil; controlError = nil
        }
        config = proposed
        readings = readings.filter { id, _ in unchanged.contains(id) }
        message = nil
    }

    func management() throws -> ManagementClient {
        guard let node = config.nodes.first(where: { $0.id == config.controllerNodeId }) else {
            throw ValidationError("请先登记并选择管理协调节点")
        }
        return ManagementClient(node: node)
    }

    func refreshControl() async {
        guard !controlRefreshing, !config.nodes.isEmpty else { return }
        controlRefreshing = true; defer { controlRefreshing = false }
        let generation = controlGeneration
        do {
            let client = try management()
            let caps: ControllerCapabilities = try await client.call("system.capabilities")
            let modeList: [ModeRevision] = try await client.call("modes.list")
            let taskList: [ManagedTask] = try await client.call("tasks.list")
            let catalog: ServiceCatalog = try await client.call("catalog.get")
            guard generation == controlGeneration else { return }
            capabilities = caps; modes = modeList; tasks = taskList; serviceCatalog = catalog; controlError = nil
        } catch {
            guard generation == controlGeneration else { return }
            capabilities = nil; serviceCatalog = nil; controlError = error.localizedDescription
        }
    }

    func saveMode(name: String, description: String, scope: [String], desired: [String: String], editing: ModeRevision?, catalogRevision: Int?) async throws {
        let generation = controlGeneration
        let document: [String: RPCValue] = ["name": .string(name), "description": .string(description),
                                          "scope": .array(scope.map(RPCValue.string)),
                                          "desired": .object(desired.mapValues(RPCValue.string))]
        var params: [String: RPCValue] = ["document": .object(document)]
        if let catalogRevision { params["catalog_revision"] = .int(catalogRevision) }
        if let editing { params["mode_id"] = .string(editing.id); params["expected_revision"] = .int(editing.revision) }
        let _: ModeRevision = try await management().call("modes.save", params)
        guard generation == controlGeneration else { throw ValidationError("连接已切换，请回到原协调节点核对保存结果") }
        await refreshControl()
    }

    func cloneMode(_ mode: ModeRevision) async {
        let generation = controlGeneration
        do {
            let _: ModeRevision = try await management().call("modes.clone", ["mode_id": .string(mode.id), "revision": .int(mode.revision), "name": .string(String(mode.name.prefix(72)) + " 副本")])
            guard generation == controlGeneration else { return }
            await refreshControl()
        } catch { if generation == controlGeneration { controlError = error.localizedDescription } }
    }

    func archiveMode(_ mode: ModeRevision) async {
        let generation = controlGeneration
        do {
            let _: RPCValue = try await management().call("modes.archive", ["mode_id": .string(mode.id)])
            guard generation == controlGeneration else { return }
            await refreshControl()
        } catch { if generation == controlGeneration { controlError = error.localizedDescription } }
    }

    func inspectController() async {
        let generation = controlGeneration
        do {
            let _: ManagedTask = try await management().call("tasks.submit", ["key": .string(UUID().uuidString), "action": .string("inspect"), "payload": .object([:])])
            guard generation == controlGeneration else { return }
            await refreshControl()
        } catch { if generation == controlGeneration { controlError = error.localizedDescription } }
    }

    func cancelTask(_ task: ManagedTask) async {
        let generation = controlGeneration
        do {
            let _: ManagedTask = try await management().call("tasks.cancel", ["task_id": .string(task.id)])
            guard generation == controlGeneration else { return }
            await refreshControl()
        } catch { if generation == controlGeneration { controlError = error.localizedDescription } }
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
