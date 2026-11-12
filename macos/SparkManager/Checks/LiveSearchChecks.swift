import Foundation
import CryptoKit
import SparkCore

private struct LiveSearchObservation: Codable {
    let query: String
    let expectedID: String
    let resultIDs: [String]
    let total: Int
}

@MainActor
func liveSearchChecks(configurationURL: URL) async throws {
    let original = try Data(contentsOf: configurationURL), config = try ConnectionConfig.decode(original)
    guard let node = config.nodes.first(where: { $0.id == config.controllerNodeId }) else { throw ValidationError("请使用已登记的协调连接") }
    let client = ManagementClient(node: node)
    let encoder = JSONEncoder(); encoder.outputFormatting = [.sortedKeys]
    func digest(_ data: Data) -> String { SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() }
    let before: RPCValue = try await client.call("tasks.list")
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    let tasks = try decoder.decode([ManagedTask].self, from: encoder.encode(before))
    let capabilities: ControllerCapabilities = try await client.call("system.capabilities")
    guard capabilities.modelInventory == true, capabilities.modelRecipes == true else { throw ValidationError("当前能力未覆盖资产与配方，不能计为完整来源实连验收") }
    let catalog: ServiceCatalog = try await client.call("catalog.get")
    let inventory: ModelInventorySnapshot = try await client.call("inventory.get")
    let recipes: [ModelRecipe] = try await client.call("recipes.list")
    let modes: [ModeRevision] = try await client.call("modes.list")
    let pages = ["运行总览", "设备资源", "模型资产", "服务目录", "运行模式", "任务中心", "API用量", "连接设置"].map {
        SearchDocument(kind: .page, objectId: $0, title: $0, subtitle: "应用页面")
    }
    let documents = GlobalSearchCatalog.documents(config: config, catalog: catalog, inventory: inventory, recipes: recipes, modes: modes, tasks: tasks, pages: pages)
    let expectedCounts: [SearchKind: Int] = [.page: pages.count, .device: config.nodes.count, .service: catalog.services.count,
        .asset: inventory.nodes.values.reduce(0) { $0 + ($1.assets?.count ?? 0) }, .recipe: recipes.count, .mode: modes.count, .task: tasks.count]
    guard expectedCounts.values.allSatisfy({ $0 > 0 }), Set(documents.map(\.id)).count == documents.count,
          expectedCounts.allSatisfy({ kind, count in documents.filter { $0.kind == kind }.count == count }) else { throw ValidationError("真实来源投影缺项或对象定位发生重名冲突") }
    var observations: [LiveSearchObservation] = []
    for document in documents {
        let result = GlobalSearch.search(document.objectId, documents: documents)
        guard result.notice == nil, result.items.contains(where: { $0.id == document.id }) else { throw ValidationError("真实对象不能按原编号检索定位："+document.kind.title) }
        observations.append(LiveSearchObservation(query: document.objectId, expectedID: document.id, resultIDs: result.items.map(\.id), total: result.total))
    }
    let gpuID = "1434b4eb9a5242abbe08c694ea50f70e"
    guard tasks.contains(where: { $0.id == gpuID && $0.status == "needs_attention" }),
          let gpu = documents.first(where: { $0.kind == .task && $0.objectId == gpuID }) else { throw ValidationError("原GPU待核查任务状态变化，请重新核对维护窗口") }
    for query in [gpuID, "待核查", "需要核查"] {
        let result = GlobalSearch.search(query, documents: documents)
        guard result.items.contains(where: { $0.id == gpu.id }), query != gpuID || result.items.first?.id == gpu.id else { throw ValidationError("原任务精确编号或中文状态检索不符") }
        observations.append(LiveSearchObservation(query: query, expectedID: gpu.id, resultIDs: result.items.map(\.id), total: result.total))
    }
    let indexedFields = documents.flatMap { [$0.title, $0.subtitle, $0.objectId, $0.parentId ?? ""] + $0.keywords }
    for node in config.nodes {
        for path in [node.identityFile, node.sshConfigFile ?? ""] where !path.isEmpty {
            guard !indexedFields.contains(where: { $0.contains(path) }) else { throw ValidationError("搜索投影包含了连接凭据或配置路径") }
        }
    }
    let after: RPCValue = try await client.call("tasks.list")
    guard before == after, try Data(contentsOf: configurationURL) == original else { throw ValidationError("检索实连前后任务或原配置变化，不能记为无变更验收") }
    let receipt: [String: Any] = ["version": 1, "server_version": capabilities.serverVersion, "controller_node_id": node.id,
        "configuration_sha256": digest(original), "task_snapshot_sha256": digest(try encoder.encode(before)),
        "tasks_unchanged": true, "configuration_unchanged": true, "mutating_rpc_calls": 0, "model_requests": false,
        "source_counts": Dictionary(uniqueKeysWithValues: expectedCounts.map { ($0.key.rawValue, $0.value) }),
        "documents": try JSONSerialization.jsonObject(with: encoder.encode(documents)),
        "queries": try JSONSerialization.jsonObject(with: encoder.encode(observations))]
    let destination = configurationURL.deletingLastPathComponent().appendingPathComponent("native-search-"+UUID().uuidString+".local.json")
    try JSONSerialization.data(withJSONObject: receipt, options: [.prettyPrinted,.sortedKeys]).write(to: destination, options: .atomic)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: destination.path)
    print("全局搜索实连通过：七类\(documents.count)对象、\(observations.count)查询，原待核查任务和连接配置未变。证据："+destination.lastPathComponent)
}
