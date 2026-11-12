import Foundation
import CryptoKit
import SparkCore

func resourceEvidenceChecks() throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("spark-resource-evidence-"+UUID().uuidString)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: root) }
    let configuration = root.appendingPathComponent("connections.json"), receipt = root.appendingPathComponent("receipt.json")
    let node = node(), base = 1_790_000_000.0
    let config = try ConnectionConfig(nodes: [node]).encoded(); try config.write(to: configuration)
    func digest(_ data: Data) -> String { SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() }
    func sample(_ time: Double) throws -> DeviceSample {
        try DeviceSample.decode(Data("{\"online\":true,\"memory\":{\"used\":1073741824},\"services\":[],\"resources\":{\"sampled_at\":\(time),\"boot_id\":\"boot\",\"errors\":{}}}".utf8))
    }
    let first = try ResourcePoint.capture(node: node, sample: sample(base), previous: nil, receivedAt: base+1)
    let second = try ResourcePoint.capture(node: node, sample: sample(base+10), previous: nil, receivedAt: base+11)
    let store = try ResourceHistoryStore(directory: root.appendingPathComponent("resource-cache"))
    try store.append(first, now: base+60); try store.append(second, now: base+60)
    func object(_ point: ResourcePoint) throws -> Any { try JSONSerialization.jsonObject(with: JSONEncoder().encode(point)) }
    func write(_ points: [ResourcePoint], raw: [[String: Any]], bytes: Data = config, nodesEmpty: Bool = false) throws {
        let nodes: [[String: Any]] = nodesEmpty ? [] : [["nodeId": node.id, "connectionKey": try ResourcePoint.connectionKey(node), "points": try points.map(object), "raw": raw]]
        let body: [String: Any] = ["version": 1, "configurationSHA256": digest(bytes), "from": base-5, "to": base+60, "modelsRequested": false, "nodes": nodes]
        try JSONSerialization.data(withJSONObject: body).write(to: receipt)
    }
    let raw: [[String: Any]] = [["receivedAt": base+1, "sampledAt": base, "bootId": "boot"], ["receivedAt": base+11, "sampledAt": base+10, "bootId": "boot"]]
    try write([first,first], raw: raw)
    rejects("资源证据不能将同一历史点重复两次冒充两轮") { try reopenResourceChecks(configurationURL: configuration, receiptURL: receipt) }
    try write([first,second], raw: [raw[0],raw[0]])
    rejects("资源证据的两轮原计数必须绑定各自原观察时间") { try reopenResourceChecks(configurationURL: configuration, receiptURL: receipt) }
    try write([first,second], raw: raw)
    try reopenResourceChecks(configurationURL: configuration, receiptURL: receipt)
    let empty = try ConnectionConfig().encoded(); try empty.write(to: configuration)
    try write([], raw: [], bytes: empty, nodesEmpty: true)
    rejects("空登记与空证据不能构成资源验收通过") { try reopenResourceChecks(configurationURL: configuration, receiptURL: receipt) }
}
