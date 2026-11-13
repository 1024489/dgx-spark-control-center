import Foundation
import SparkCore

func registryChecks() throws {
    let nodeSpec: RPCValue = .object(["label": .string("主节点"), "role": .string("spark"), "reserved_memory_gib": .int(4)])
    let service: RPCValue = .object(["label": .string("问答"), "node": .string("head_node"), "driver": .string("legacy_engine"),
        "members": .object(["head_node": .string("engine_one")]), "allocations": .object(["head_node": .object(["fraction": .number(0.6)])]),
        "depends_on": .array([]), "protected": .bool(false), "claims": .object(["head.gpu": .string("qwen")]), "actions": .array([.string("start"), .string("stop")])])
    let document: [String: RPCValue] = ["version": .int(1), "nodes": .object(["head_node": nodeSpec]), "services": .object(["chat_service": service])]
    func snapshot(_ document: [String: RPCValue], revision: Int = 3) -> RegistrySnapshot {
        RegistrySnapshot(document: document.merging(["revision": .int(revision)]) { _, new in new })
    }
    let original = try RegistryDraft(snapshot: snapshot(document))
    expect(original.revision == 3 && original.nodes["head_node"]?.label == "主节点" && original.services["chat_service"]?.members["head_node"] == "engine_one", "目录解码保留含下划线的节点服务与实际绑定ID")
    let params = try original.parameters()
    expect(params["document"] == .object(document) && params["expected_revision"] == .int(3), "目录编辑完整保留资源依赖保护共享声明及原修订CAS")
    var edited = original; edited.nodes["head_node"]?.label = "新名称"
    let diff = edited.changes(from: original)
    expect(diff.count == 1 && diff.first?.id == "/nodes/head_node/label", "目录差异定位具体节点字段")
    let encoded = try JSONEncoder().encode(RPCValue.object(["version": .int(1), "id": .string("r"), "ok": .bool(true), "result": .object(["document": .object(document.merging(["revision": .int(3)]) { _, v in v })])]))
    let decoded: RegistrySnapshot = try RPCCodec.decode(encoded, requestID: "r")
    let decodedParameters = try RegistryDraft(snapshot: decoded).parameters()
    expect(decodedParameters == params, "实际RPC蛇形字段策略不重写业务对象ID")
    rejects("缺少document字段不能当作空目录") { let _: RegistrySnapshot = try RPCCodec.decode(Data(#"{"version":1,"id":"r","ok":true,"result":{}}"#.utf8), requestID: "r") }
    let empty = try RegistryDraft(snapshot: RegistrySnapshot(document: nil))
    expect(empty.revision == 0 && empty.nodes.isEmpty, "明确null表示未配置目录")
    rejects("空目录草稿不能提交") { _ = try empty.parameters() }
    func changedNode(_ fields: [String: RPCValue]) throws -> RegistryDraft {
        var value = document
        guard case .object(var n) = nodeSpec else { fatalError() }; n.merge(fields) { _, v in v }
        value["nodes"] = .object(["head_node": .object(n)])
        return try RegistryDraft(snapshot: snapshot(value))
    }
    rejects("不能精确表示的大整数预算不可由表单静默取整") { _ = try changedNode(["reserved_memory_gib": .int(9_007_199_254_740_993)]) }
    let oversizedJSON = String(decoding: encoded, as: UTF8.self).replacingOccurrences(of: "\"reserved_memory_gib\":4", with: "\"reserved_memory_gib\":9223372036854775809")
    rejects("真实JSON超Int范围整数不能经Double回退后静默保存") {
        let value: RegistrySnapshot = try RPCCodec.decode(Data(oversizedJSON.utf8), requestID: "r")
        _ = try RegistryDraft(snapshot: value)
    }
    let decimal = try RegistryDraft.parseBudget("0.60")
    expect(decimal == 0.6, "预算表单保留等价小数输入")
    for text in ["9007199254740993", "1e30", "nan", "-1"] {
        rejects("预算表单不接受会取整或超出可表示范围的输入") { _ = try RegistryDraft.parseBudget(text) }
    }
    for fields in [["future": RPCValue.bool(true)], ["role": .string("other")], ["reserved_memory_gib": .int(-1)]] {
        rejects("目录节点未知字段角色或非法预留不能静默保存") { _ = try changedNode(fields) }
    }
    func changedService(_ fields: [String: RPCValue]) throws -> RegistryDraft {
        var value = document
        guard case .object(var s) = service else { fatalError() }; s.merge(fields) { _, v in v }
        value["services"] = .object(["chat_service": .object(s)])
        return try RegistryDraft(snapshot: snapshot(value))
    }
    // 当前Foundation API在原实现上已拒绝这些输入；本组为协议边界回归，不作为RED证据。
    for suffix in ["\n", "\r", "\r\n"] {
        rejects("资源声明标识符须整串匹配，不能带尾随换行") { _ = try changedService(["claims": .object(["head.gpu": .string("qwen"+suffix)])]) }
        rejects("节点绑定不能带尾随换行") { _ = try changedService(["members": .object(["head_node": .string("engine"+suffix)])]) }
        rejects("模式草稿设备标识符不能带尾随换行") { _ = try ModeDraft(name: "x", description: "", scope: ["head"+suffix], desired: ["vector":"running"]).parameters(editing: nil, catalog: nil) }
    }
    for fields in [["command": RPCValue.string("not allowed")], ["protected": .int(1)], ["driver": .string("future")],
                   ["members": .object(["outside": .string("engine")])], ["actions": .array([.string("reload")])],
                   ["allocations": .object(["head_node": .object(["fraction": .number(1.1)])])],
                   ["allocations": .object(["head_node": .object(["fraction": .number(0.5), "gib": .int(1)])])],
                   ["allocations": .object(["head_node": .object(["exclusive": .bool(false)])])],
                   ["depends_on": .array([.string("missing")])]] {
        rejects("目录服务字段参与者资源依赖及能力按协议校验") { _ = try changedService(fields) }
    }
    var duplicate = original; duplicate.services["duplicate"] = original.services["chat_service"]
    rejects("同一实际节点绑定不能登记成两个服务") { _ = try duplicate.parameters() }
    var cycle = original
    var other = cycle.services["chat_service"]!; other.members["head_node"] = "engine_two"; other.dependsOn = ["chat_service"]
    cycle.services["other"] = other; cycle.services["chat_service"]?.dependsOn = ["other"]
    rejects("目录依赖环不能提交") { _ = try cycle.parameters() }
    var wrongRole = original; wrongRole.nodes["head_node"]?.role = "integration"
    rejects("非Spark节点不能提供模型资源预算") { _ = try wrongRole.parameters() }
    var future = document; future["future"] = .bool(true)
    rejects("顶层未来字段不能由旧表单丢弃") { _ = try RegistryDraft(snapshot: snapshot(future)) }
    var futureVersion = document; futureVersion["version"] = .int(2)
    rejects("未来目录schema不能编辑") { _ = try RegistryDraft(snapshot: snapshot(futureVersion)) }
    rejects("目录修订到达协议上限不继续递增") { _ = try RegistryDraft(snapshot: snapshot(document, revision: Int(Int32.max))).parameters() }

    let payload = try edited.parameters()
    let operation = try OperationSubmission(action: .registrySave, payload: payload, identity: "uid:501", controller: node())
    let capData = Data(#"{"version":1,"id":"r","ok":true,"result":{"protocol_version":1,"server_version":"0.19.0","identity":"uid:501","role":"admin","author_modes":true,"execute_modes":false,"inspect":true,"configuration_task_actions":["registry_save"]}}"#.utf8)
    let caps: ControllerCapabilities = try RPCCodec.decode(capData, requestID: "r")
    expect(operation.permitsSubmit(caps) && operation.permitsWithdrawal(caps), "登记目录统一操作要求明确配置动作能力")
    try operation.validateCatalogRevision(3)
    rejects("目录待确认请求不能跟随新版本") { try operation.validateCatalogRevision(4) }
    let taskData = try JSONEncoder().encode(RPCValue.object(["version": .int(1), "id": .string("r"), "ok": .bool(true), "result": .object([
        "id": .string("registry-task"), "actor": .string(operation.identity), "idem_key": .string(operation.key), "action": .string("registry_save"),
        "created_at": .int(100), "status": .string("succeeded"), "payload": .object(operation.payload)])]))
    let task: ManagedTask = try RPCCodec.decode(taskData, requestID: "r")
    try operation.validateAccepted(task, identity: operation.identity)
    func report(_ after: [String: RPCValue], revision: Int) -> [String: RPCValue] {
        ["configuration": .object(["kind": .string("registry"), "operation": .string("registry_save"),
            "before": .object(document.merging(["revision": .int(3)]) { _, v in v }), "after": .object(after.merging(["revision": .int(revision)]) { _, v in v })])]
    }
    guard case let .object(newDocument)? = payload["document"] else { fatalError() }
    let outcome = try RegistryConfigurationOutcome(task: task, checkpoints: report(newDocument, revision: 4))
    expect(outcome.after.revision == 4 && outcome.after.nodes["head_node"]?.label == "新名称", "目录成功结果核对原CAS及完整新正文")
    rejects("目录错修订回执不显示成功") { _ = try RegistryConfigurationOutcome(task: task, checkpoints: report(newDocument, revision: 5)) }
    rejects("目录错正文回执不显示成功") { _ = try RegistryConfigurationOutcome(task: task, checkpoints: report(document, revision: 4)) }
    try registryJournalChecks()
}

private func registryJournalChecks() throws {
    let nodes = Dictionary(uniqueKeysWithValues: (0..<32).map { ("node_\($0)", RegistryNodeSpec(label: "设备\($0)", role: "spark", reservedMemoryGib: 1)) })
    var services: [String: RegistryServiceSpec] = [:]
    for index in 0..<128 {
        services["service_\(index)"] = RegistryServiceSpec(label: "服务\(index)", node: "node_0", driver: "legacy_engine",
            members: nodes.mapValues { _ in "engine_\(index)" }, allocations: nodes.mapValues { _ in .gib(1) },
            claims: Dictionary(uniqueKeysWithValues: (0..<16).map { ("resource_\($0)", "group_\($0)") }), actions: ["start", "stop"])
    }
    let draft = RegistryDraft(revision: 1, nodes: nodes, services: services)
    let operation = try OperationSubmission(action: .registrySave, payload: draft.parameters(), identity: "uid:test", controller: node())
    let wire = try RPCCodec.request(id: UUID().uuidString, method: "tasks.submit", params: operation.parameters)
    expect(wire.count > 65_536 && wire.count < 1024*1024, "合法32节点128服务目录超过旧64KiB主记录限制但可编码为管理请求")
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("spark-large-registry-" + UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: directory) }
    let journal = SubmissionJournal(directory: directory), pending = PendingSubmission.operation(operation)
    try journal.saveOperation(operation); try journal.confirmPendingDurable(pending)
    let recovered = try SubmissionJournal(directory: directory).loadPending()
    expect(recovered == pending, "大目录重开后保留完整正文认证身份连接及原请求键")
    let original = try Data(contentsOf: journal.fileURL)
    let attributes = try FileManager.default.attributesOfItem(atPath: journal.fileURL.path)
    expect((attributes[.posixPermissions] as? NSNumber)?.intValue == 0o600, "扩容后的原请求仍以私有权限保存")
    var oversized = draft
    for id in oversized.services.keys {
        oversized.services[id]?.claims = Dictionary(uniqueKeysWithValues: (0..<64).map { ("resource_\($0)", String(repeating: "x", count: 120)) })
    }
    let tooLarge = try OperationSubmission(action: .registrySave, payload: oversized.parameters(), identity: "uid:test", controller: node())
    rejects("超过RPC上限的目录请求不能编码") { _ = try RPCCodec.request(id: UUID().uuidString, method: "tasks.submit", params: tooLarge.parameters) }
    rejects("超大新请求不得覆盖已有大目录主记录") { try journal.saveOperation(tooLarge) }
    let retained = try Data(contentsOf: journal.fileURL)
    expect(retained == original, "拒绝新请求后原大目录记录逐字节保留")
    try journal.clearPending(pending)
    rejects("超过RPC上限的目录请求在空槽也必须拒绝持久保存") { try journal.saveOperation(tooLarge) }
    expect(!FileManager.default.fileExists(atPath: journal.fileURL.path), "拒绝网络超限请求时不留下无法提交的新记录")
    let boundary = try registryBoundaryOperation(jsonBytes: 1024*1024-2)
    let boundaryWire = try RPCCodec.request(id: UUID().uuidString, method: "tasks.submit", params: boundary.parameters)
    expect(boundaryWire.count == 1024*1024-2, "合法ASCII目录准确落在提交可编码但撤销加换行会超限的末两字节边界")
    rejects("原请求若无法按同一参数撤销，保存前必须拒绝") { try journal.saveOperation(boundary) }
    expect(!FileManager.default.fileExists(atPath: journal.fileURL.path), "撤销帧超限时不创建主记录")
    let padding = String(repeating: "x", count: 1024*1024)
    let overhead = try JSONEncoder().encode(["version": RPCValue.int(1), "id": .string(String(repeating: "0", count: 36)), "method": .string("tasks.submit"), "params": .object(["padding": .string("")])]).count
    let exact = ["padding": RPCValue.string(String(padding.prefix(1024*1024-overhead)))]
    rejects("RPC正文恰好1MiB时必须为实际帧换行拒绝") { _ = try RPCCodec.request(id: String(repeating: "0", count: 36), method: "tasks.submit", params: exact) }
    let framed = try RPCCodec.request(id: String(repeating: "0", count: 36), method: "tasks.submit", params: ["padding": .string(String(padding.prefix(1024*1024-overhead-1)))])
    expect(framed.count+1 == 1024*1024, "RPC边界计算包含服务端帧换行")
    var oversizedRecord = original
    oversizedRecord.append(Data(repeating: 32, count: 2*1024*1024+1-original.count))
    let validRecord = try JSONDecoder().decode(PendingSubmission.self, from: oversizedRecord)
    expect(validRecord == pending, "超上限读取用例保持有效JSON，不能靠解码失败冒充大小检查")
    try oversizedRecord.write(to: journal.fileURL)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: journal.fileURL.path)
    rejects("超过新主记录上限的文件仍拒绝读取") { _ = try journal.loadPending() }
}

private func registryBoundaryOperation(jsonBytes: Int) throws -> OperationSubmission {
    var service = RegistryServiceSpec(label: "S", node: "n", driver: "observe", members: ["n":"b"], allocations: ["n": .gib(1)])
    let nodes = ["n": RegistryNodeSpec(label: "N", role: "spark", reservedMemoryGib: 1)]
    func operation(_ service: RegistryServiceSpec) throws -> OperationSubmission {
        try OperationSubmission(action: .registrySave, payload: RegistryDraft(revision: 1, nodes: nodes, services: ["s":service]).parameters(), identity: "uid:test", controller: node())
    }
    let base = try operation(service)
    var remaining = jsonBytes - (try RPCCodec.request(id: UUID().uuidString, method: "tasks.submit", params: base.parameters)).count
    while remaining > 0 {
        let key = "resource_\(service.claims.count)", overhead = key.utf8.count+5+(service.claims.isEmpty ? 0 : 1)
        if remaining > overhead {
            let count = min(128, remaining-overhead)
            service.claims[key] = String(repeating: "x", count: count); remaining -= overhead+count
        } else { service.label += String(repeating: "x", count: remaining); remaining = 0 }
    }
    return try operation(service)
}
