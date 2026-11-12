import Foundation
import SparkCore

func connectionVersionChecks() throws {
    var failures: [String] = []
    func check(_ value: Bool, _ label: String) { checks += 1; if !value { failures.append(label) } }
    func reject(_ label: String, _ body: () throws -> Void) {
        checks += 1
        do { try body(); failures.append(label) } catch { }
    }
    var imported = node(); imported.group = "实验"; imported.sshConfigFile = "/tmp/reference"
    let current = ConnectionConfig(nodes: [imported], controllerNodeId: imported.id)
    let document = try JSONSerialization.jsonObject(with: current.encoded()) as! [String: Any]
    check(document["version"] as? Int == 3, "含新SSH来源字段的连接配置必须使用新版本，防旧应用忽略字段")
    let v1 = try ConnectionConfig.decode(ConnectionConfig(version: 1, nodes: [node()]).encoded())
    check(v1.version == 3 && v1.controllerNodeId == node().id, "旧版1迁移到3并保留原默认协调选择")
    let v2 = try ConnectionConfig.decode(ConnectionConfig(version: 2, nodes: [node()]).encoded())
    check(v2.version == 3 && v2.controllerNodeId == nil, "旧版2迁移到3且不自动选择协调节点")
    reject("旧版本不能夹带新SSH引用字段") { try ConnectionConfig(version: 2, nodes: [imported]).validate() }
    let update = try ConnectionConfig(nodes: [node()]).upsertingNode(imported, replacing: node())
    check(update.version == 3 && update.removingNode(imported.id).version == 3, "编辑和移除保持当前配置版本")
    var version3 = document; version3["version"] = 3
    do {
        let restored = try ConnectionConfig.decode(JSONSerialization.data(withJSONObject: version3))
        check(restored.nodes == current.nodes && restored.version == 3, "版本3完整恢复分组和SSH配置引用")
    } catch { checks += 1; failures.append("版本3完整恢复分组和SSH配置引用") }
    if !failures.isEmpty { fatalError("连接版本检查失败：" + failures.joined(separator: "；")) }
}
