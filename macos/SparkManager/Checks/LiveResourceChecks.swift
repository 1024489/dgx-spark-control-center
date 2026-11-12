import Foundation
import CryptoKit
import SparkCore

private struct ResourceLiveRaw: Codable {
    struct Interface: Codable { let rxBytes: UInt64?; let txBytes: UInt64?; let up: Bool? }
    let receivedAt: Double
    let sampledAt: Double
    let bootId: String?
    let uptimeSeconds: Double?
    let cpuTotal: Double?
    let cpuIdle: Double?
    let memoryUsed: Double?
    let swapUsed: Double?
    let diskFree: Double?
    let gpuPercent: Double?
    let temperatureC: Double?
    let powerW: Double?
    let network: [String: Interface]?
    init(_ sample: DeviceSample, receivedAt: Double) {
        self.receivedAt = receivedAt; sampledAt = sample.resources.sampledAt
        bootId = sample.resources.bootId; uptimeSeconds = sample.resources.uptimeSeconds
        cpuTotal = sample.resources.cpu?.total; cpuIdle = sample.resources.cpu?.idle
        memoryUsed = sample.memory.used; swapUsed = sample.memory.swapUsed; diskFree = sample.resources.disk?.free
        gpuPercent = sample.resources.gpu?.utilizationPercent; temperatureC = sample.resources.gpu?.temperatureC; powerW = sample.resources.gpu?.powerW
        network = sample.resources.network?.mapValues { Interface(rxBytes: $0.rxBytes, txBytes: $0.txBytes, up: $0.up) }
    }
}

private struct ResourceLiveNode: Codable {
    let nodeId: String
    let connectionKey: String
    var raw: [ResourceLiveRaw] = []
    var points: [ResourcePoint] = []
}

private struct ResourceLiveReceipt: Codable {
    let version: Int
    let configurationSHA256: String
    let from: Double
    var to: Double
    var nodes: [ResourceLiveNode]
    let modelsRequested: Bool
}

private func resourceChecksum(_ data: Data) -> String { SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() }

@MainActor
func liveResourceChecks(configurationURL: URL, programURL: URL) async throws {
    let original = try Data(contentsOf: configurationURL), config = try ConnectionConfig.decode(original)
    guard !config.nodes.isEmpty else { throw ValidationError("资源实连需要原登记设备") }
    let program = try String(contentsOf: programURL, encoding: .utf8)
    let store = try ResourceHistoryStore(directory: configurationURL.deletingLastPathComponent().appendingPathComponent("resource-cache"))
    let start = Date().timeIntervalSince1970
    var receipt = ResourceLiveReceipt(version: 1, configurationSHA256: resourceChecksum(original), from: start-5, to: start,
        nodes: try config.nodes.map { ResourceLiveNode(nodeId: $0.id, connectionKey: try ResourcePoint.connectionKey($0)) }, modelsRequested: false)
    var previous: [String: DeviceSample] = [:]
    for round in 0..<2 {
        if round == 1 { try await Task.sleep(nanoseconds: 11_000_000_000) }
        for (index, node) in config.nodes.enumerated() {
            let sample = try await ReadOnlySampler.sample(node: node, program: program)
            let received = Date().timeIntervalSince1970
            let point = try ResourcePoint.capture(node: node, sample: sample, previous: previous[node.id], receivedAt: received)
            guard point.health == .fresh, (point.value(.memoryGiB) ?? 0) > 0 else { throw ValidationError("实际资源采样未取得新鲜有效的内存值") }
            if round == 1 {
                guard let network = sample.networkPoint, !NetworkRates.calculate(previous: previous[node.id]?.networkPoint, current: network).isEmpty,
                      point.value(.cpuPercent) != nil, point.value(.rxMiBPerSecond) != nil, point.value(.txMiBPerSecond) != nil else {
                    throw ValidationError("实际CPU或连续启用物理网口的差分尚未取得，不生成通过证据")
                }
            }
            try store.append(point, now: received)
            receipt.nodes[index].raw.append(ResourceLiveRaw(sample, receivedAt: received))
            receipt.nodes[index].points.append(point)
            previous[node.id] = sample
            print("资源实连第\(round+1)轮：" + node.label + "已采样并写入本机展示缓存。")
        }
    }
    receipt.to = Date().timeIntervalSince1970+5
    for (index, node) in config.nodes.enumerated() {
        let stored = try store.query(node: node, from: receipt.from, to: receipt.to)
        guard receipt.nodes[index].points.allSatisfy(stored.contains) else { throw ValidationError("实际观察点未能从缓存精确回读") }
    }
    guard try Data(contentsOf: configurationURL) == original else { throw ValidationError("正式连接在资源验收期间变化，未形成通过记录") }
    let encoder = JSONEncoder(); encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    let destination = configurationURL.deletingLastPathComponent().appendingPathComponent("native-resource-history-"+UUID().uuidString+".local.json")
    try encoder.encode(receipt).write(to: destination, options: .atomic)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: destination.path)
    print("资源实连通过；原连接未改，未请求模型。独立进程回读证据：" + destination.lastPathComponent)
}

func reopenResourceChecks(configurationURL: URL, receiptURL: URL) throws {
    let original = try Data(contentsOf: configurationURL), config = try ConnectionConfig.decode(original)
    let data = try Data(contentsOf: receiptURL)
    guard data.count <= 1_048_576 else { throw ValidationError("资源证据文件超过上限") }
    let receipt = try JSONDecoder().decode(ResourceLiveReceipt.self, from: data)
    guard !config.nodes.isEmpty, receipt.version == 1, receipt.modelsRequested == false, receipt.configurationSHA256 == resourceChecksum(original),
          receipt.nodes.count == config.nodes.count, Set(receipt.nodes.map(\.nodeId)) == Set(config.nodes.map(\.id)) else {
        throw ValidationError("资源回读证据与原登记设备不一致")
    }
    let directory = configurationURL.deletingLastPathComponent().appendingPathComponent("resource-cache")
    guard FileManager.default.fileExists(atPath: directory.appendingPathComponent("resource-history.sqlite").path) else { throw ValidationError("原资源缓存不存在，不创建替代缓存") }
    let store = try ResourceHistoryStore.openReadOnly(directory: directory)
    for expected in receipt.nodes {
        guard let node = config.nodes.first(where: { $0.id == expected.nodeId }), try ResourcePoint.connectionKey(node) == expected.connectionKey,
              expected.points.count == 2, expected.raw.count == 2,
              expected.points.allSatisfy({ $0.receivedAt.isFinite && (0..<253_402_300_800).contains($0.receivedAt) }),
              expected.points[1].receivedAt > expected.points[0].receivedAt,
              Int64(expected.points[0].receivedAt/10) != Int64(expected.points[1].receivedAt/10),
              zip(expected.points,expected.raw).allSatisfy({ point, raw in
                  point.nodeId == node.id && point.connectionKey == expected.connectionKey && point.health == .fresh &&
                  point.receivedAt == raw.receivedAt && point.sampledAt == raw.sampledAt && point.bootId == raw.bootId
              }) else { throw ValidationError("资源回读证据缺少原目标、两轮独立观察或原计数绑定") }
        let points = try store.query(node: node, from: receipt.from, to: receipt.to)
        guard expected.points.allSatisfy(points.contains) else { throw ValidationError("独立进程未能读取全部原资源观察点") }
    }
    guard try Data(contentsOf: configurationURL) == original else { throw ValidationError("资源回读期间正式连接变化") }
    print("原资源记录核对通过：\(receipt.nodes.count)个原登记目标、\(receipt.nodes.count*2)个原观察点；本调用未发起SSH采样或模型请求。")
}
