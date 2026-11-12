import Foundation
import SparkCore

func connectionGroupingChecks() throws {
    let original = node()
    let legacy = try JSONEncoder().encode(original)
    let decoded = try JSONDecoder().decode(NodeConnection.self, from: legacy)
    expect(decoded.group == nil && decoded.sshConfigFile == nil, "旧连接及原请求缺少分组/配置文件引用时保持兼容")
    var grouped = original; grouped.group = "生产设备"
    let groupedConfig = ConnectionConfig(nodes: [grouped], controllerNodeId: grouped.id)
    try groupedConfig.validate(preserving: original)
    expect(groupedConfig.groups == ["生产设备"], "设备分组作为元数据保留且不改变原请求目标")
    let roundtrip = try ConnectionConfig.decode(groupedConfig.encoded())
    expect(roundtrip.nodes[0].group == "生产设备", "分组可持久往返")
    for invalid in ["", "   ", "组\n别", String(repeating: "组", count: 81)] {
        grouped.group = invalid
        rejects("无效设备分组拒绝保存") { try grouped.validate() }
    }
    var referenced = original; referenced.sshConfigFile = "/tmp/ssh config"
    let args = try SSHCommand.readOnly(referenced)
    let index = args.firstIndex(of: "-F")
    expect(index != nil && args[index! + 1] == "/tmp/ssh config", "自定义SSH配置以单独参数引用并保留空格")
    expect(args.contains("StrictHostKeyChecking=yes") && args.contains("ClearAllForwardings=yes"), "配置导入后严格主机校验和转发约束保留")
    expect(args.contains("UpdateHostKeys=no") && args.contains("CheckHostIP=no"), "只读SSH命令禁止自动改写主机密钥和IP信任记录")
    rejects("待确认请求不能换成另一SSH配置文件") {
        try ConnectionConfig(nodes: [referenced], controllerNodeId: referenced.id).validate(preserving: original)
    }
    for invalid in ["relative-config", "", "/tmp/config\nother"] {
        referenced.sshConfigFile = invalid
        rejects("不明确或带控制符的SSH配置路径拒绝保存") { try referenced.validate() }
    }
    let operation = try OperationSubmission(action: .recipeArchive, payload: ["recipe_id": .string("r"), "expected_revision": .int(1)], identity: "uid:test", controller: original)
    let restored = try JSONDecoder().decode(OperationSubmission.self, from: JSONEncoder().encode(operation))
    expect(restored.matchesController(roundtrip.nodes[0]), "旧提交记录在仅分组变化后仍可查询原请求")
}
