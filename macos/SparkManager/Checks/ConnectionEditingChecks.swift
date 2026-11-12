import Foundation
import SparkCore

func connectionEditingChecks() throws {
    let original = NodeConnection(id: "first", label: "第一台", host: "192.0.2.11", user: "spark", sshAlias: "Spark1", identityFile: "~/.ssh/original", probes: [Probe(name: "问答", port: 8000, path: "/health")])
    let other = NodeConnection(id: "second", label: "第二台", host: "192.0.2.12", user: "spark")
    let current = ConnectionConfig(nodes: [original, other], controllerNodeId: original.id)
    var edited = original
    edited.label = "主节点"; edited.host = "192.0.2.21"; edited.user = "operator"; edited.sshAlias = "MainSpark"; edited.sshPort = 2222
    edited.identityFile = "~/.ssh/selected"; edited.python = "/usr/bin/python3"; edited.diskPath = "/models"
    edited.probes = [Probe(name: "向量", port: 8010, path: "/metrics"), Probe(name: "问答", port: 8000, path: "/health")]
    let changed = try current.upsertingNode(edited, replacing: original)
    expect(changed.nodes == [edited, other] && changed.controllerNodeId == original.id, "编辑保留设备ID、列表顺序及协调选择")
    let decoded = try ConnectionConfig.decode(changed.encoded())
    expect(decoded.nodes == changed.nodes, "编辑全部连接字段和探针可持久往返")
    var renamed = original; renamed.label = "只改名称"
    let concurrent = try current.upsertingNode(renamed, replacing: original)
    rejects("旧表单不能覆盖已变化的原节点") { _ = try concurrent.upsertingNode(edited, replacing: original) }
    var rebound = edited; rebound.id = "different"
    rejects("编辑不能改写稳定设备ID") { _ = try current.upsertingNode(rebound, replacing: original) }
    rejects("原节点已移除不能用编辑重新添加") { _ = try current.removingNode(original.id).upsertingNode(edited, replacing: original) }
    rejects("新增不能静默替换已有ID") { _ = try current.upsertingNode(edited) }
    var duplicate = other; duplicate.id = "third"
    rejects("编辑不能形成重复SSH目标") { _ = try current.upsertingNode(duplicate) }
    duplicate.sshPort = 2222
    let added = try current.upsertingNode(duplicate)
    expect(added.nodes.count == 3, "不同端口可登记独立SSH目标")
    var invalid = edited; invalid.sshPort = 0
    rejects("编辑的无效端口不可保存") { _ = try current.upsertingNode(invalid, replacing: original) }
    invalid = edited; invalid.probes[0].path = "/run-command"
    rejects("编辑探针仍只允许固定GET路径") { _ = try current.upsertingNode(invalid, replacing: original) }
    invalid = edited; invalid.probes[1].name = invalid.probes[0].name
    rejects("同节点探针名称不能重复，避免健康列表复用错误") { _ = try current.upsertingNode(invalid, replacing: original) }
    let removed = try current.removingNode(original)
    expect(removed.controllerNodeId == nil, "确认移除协调节点后清空选择")
    rejects("移除确认不能删除确认后已变化的节点") { _ = try concurrent.removingNode(original) }
    var cosmetic = original; cosmetic.label = "原请求仍可查询"; cosmetic.diskPath = "/data"; cosmetic.probes = []
    let harmless = try current.upsertingNode(cosmetic, replacing: original)
    try harmless.validate(preserving: original)
    var switched = current; switched.controllerNodeId = other.id
    try switched.validate(preserving: original)
    expect(switched.controllerNodeId == other.id, "待确认原连接保留时可切换观察其他协调节点")
    for field in ["id", "host", "user", "alias", "port", "key", "python"] {
        var target = original
        switch field {
        case "id": target.id = "newID"
        case "host": target.host = "192.0.2.31"
        case "user": target.user = "different"
        case "alias": target.sshAlias = "different"
        case "port": target.sshPort = 2222
        case "key": target.identityFile = "~/.ssh/different"
        default: target.python = "/usr/bin/python3"
        }
        rejects("待确认请求保护原连接字段：" + field) {
            try ConnectionConfig(nodes: [target, other], controllerNodeId: other.id).validate(preserving: original)
        }
    }
    rejects("待确认请求的原协调节点不能移除") { try current.removingNode(original.id).validate(preserving: original) }
}
