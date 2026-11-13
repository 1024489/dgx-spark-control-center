import Foundation
import SparkCore

func diagnosticTask(_ operation: OperationSubmission, id: String = String(repeating: "a", count: 32), status: String = "succeeded", at: Double = 100) throws -> ManagedTask {
    let raw: [String: RPCValue] = ["id": .string(id), "actor": .string(operation.identity), "idem_key": .string(operation.key), "action": .string(operation.action.rawValue), "payload": .object(operation.payload), "status": .string(status), "created_at": .number(at)]
    return try RPCCodec.decode(JSONEncoder().encode(RPCValue.object(["version": .int(1), "id": .string("d"), "ok": .bool(true), "result": .object(raw)])), requestID: "d")
}

func diagnosticCapabilities(role: String = "admin", inspect: Bool = true, identity: String = "uid:secret") throws -> ControllerCapabilities {
    let raw: [String: RPCValue] = ["protocol_version": .int(1), "server_version": .string("0.17.0"), "identity": .string(identity), "role": .string(role), "inspect": .bool(inspect), "author_modes": .bool(false), "execute_modes": .bool(false)]
    return try RPCCodec.decode(JSONEncoder().encode(RPCValue.object(["version": .int(1), "id": .string("d"), "ok": .bool(true), "result": .object(raw)])), requestID: "d")
}

func diagnosticChecks() throws {
    let now = Date(timeIntervalSince1970: 110)
    let operation = try OperationSubmission(action: .inspect, payload: [:], identity: "uid:secret", controller: node(), now: Date(timeIntervalSince1970: 100))
    let admin = try diagnosticCapabilities(), op = try diagnosticCapabilities(role: "operator"), viewer = try diagnosticCapabilities(role: "viewer")
    expect(operation.permitsSubmit(admin) && operation.permitsSubmit(op), "诊断接入统一主记录，admin与operator按明确能力提交")
    expect(!operation.permitsWithdrawal(op), "现有协调协议不支持诊断撤销，不因inspect能力推断可撤销")
    var lateRetryAllowed = false
    do { try operation.validateForRetry(identity: operation.identity, now: Date(timeIntervalSince1970: 1000)); lateRetryAllowed = true } catch {}
    expect(lateRetryAllowed, "只读空参数原诊断可在超时后按同一键重试，不永久占槽")
    let unsupported = try diagnosticCapabilities(inspect: false), changedIdentity = try diagnosticCapabilities(identity: "other")
    expect(!operation.permitsSubmit(viewer) && !operation.permitsSubmit(unsupported), "诊断不能由viewer或缺能力身份提交")
    expect(!operation.permitsSubmit(changedIdentity), "诊断不能沿用已变化身份")
    rejects("诊断不接受命令、路径或其他参数") { _ = try OperationSubmission(action: .inspect, payload: ["command": .string("secret")], identity: "uid:secret", controller: node()) }
    let task = try diagnosticTask(operation)
    let reference = try InspectionReference(submission: operation, task: task)
    let source: [String: Any] = [
        "online": true,
        "resources": ["sampled_at": 105, "boot_id": "SECRET_BOOT", "uptime_seconds": 30,
                      "cpu": ["total": 100, "idle": 50],
                      "gpu": ["utilization_percent": 25, "temperature_c": 45, "power_w": 50],
                      "disk": ["total": 2000, "free": 1500, "used": 500],
                      "network": ["SECRET_IFACE": ["rx_bytes": 100, "tx_bytes": 200, "up": true]],
                      "errors": ["SECRET_PATH": "SECRET_ERROR"], "raw": "SECRET_RESPONSE"],
        "memory": ["total": 1000, "available": 400, "used": 600, "swap_used": 0],
        "services": [["name": "SECRET_PROBE", "healthy": false, "num_requests_waiting": 4, "error": "SECRET_PROMPT"]],
        "environment": ["python": "3.12.3", "docker": ["available": true, "version": "28.3.3", "credentials": "SECRET_DOCKER"]],
        "api_key": "SECRET_KEY", "answer": "SECRET_ANSWER"
    ]
    let sample = try DeviceSample.decode(JSONSerialization.data(withJSONObject: source))
    let rawSample = try JSONDecoder().decode(RPCValue.self, from: JSONSerialization.data(withJSONObject: source))
    let checkpoints: [String: RPCValue] = ["inspection": .object(["system": .string("Linux"), "architecture": .string("aarch64"), "sample": rawSample, "credentials": .string("SECRET_CREDENTIAL")]), "extra": .string("SECRET_EXTRA")]
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    let events = try decoder.decode([TaskEvent].self, from: Data(#"[{"seq":1,"status":"queued","message":"SECRET_LOG","at":100},{"seq":2,"status":"succeeded","message":"SECRET_LOG","at":109}]"#.utf8))
    let inspection = try DiagnosticInspection(reference: reference, task: task, checkpoints: checkpoints, events: events)
    rejects("诊断结果必须来自原任务编号") { _ = try DiagnosticInspection(reference: reference, task: diagnosticTask(operation, id: String(repeating: "b", count: 32)), checkpoints: checkpoints, events: events) }
    rejects("未完成诊断不能标为成功采集") { _ = try DiagnosticInspection(reference: reference, task: diagnosticTask(operation, status: "running"), checkpoints: checkpoints, events: events) }
    rejects("缺少原诊断结果不能创建包") { _ = try DiagnosticInspection(reference: reference, task: task, checkpoints: [:], events: events) }
    rejects("逆序诊断事件不能伪装成完整日志") { _ = try DiagnosticInspection(reference: reference, task: task, checkpoints: checkpoints, events: events.reversed()) }
    let readings = [DiagnosticNodeReading(id: "SECRET_NODE", sample: sample, receivedAt: 106, cpuPercent: nil, collectionFailed: false),
                    DiagnosticNodeReading(id: "SECRET_MISSING", sample: nil, receivedAt: nil, cpuPercent: nil, collectionFailed: true)]
    let package = try DiagnosticPackage(appVersion: "0.26.0", build: "30", capabilities: admin, catalog: nil, modes: [], tasks: [task], readings: readings, inspection: inspection, now: now)
    let data = try package.encoded(), text = String(decoding: data, as: UTF8.self)
    expect(!text.contains("SECRET") && !text.contains("uid:secret") && !text.contains(node().host) && !text.contains(operation.key), "白名单投影排除任意字段、主机、身份、原请求键、提示词及原文日志")
    expect(text.contains("aarch64") && text.contains("Linux") && text.contains("0.17.0"), "诊断保留受支持的组件版本及平台")
    expect(package.nodeCount == 2 && package.taskCount == 1 && package.payloadSHA256.count == 64, "预览计数和完整性摘要来自实际编码内容")
    let verified = try DiagnosticPackage.verify(data: data), encodedAgain = try package.encoded()
    expect(verified == package.payloadSHA256, "导出信封摘要可独立重算核对")
    expect(data == encodedAgain, "冻结诊断快照重复编码一致")
    let envelope = try JSONSerialization.jsonObject(with: data) as! [String: Any]
    let payload = envelope["payload"] as! [String: Any], nodes = payload["nodes"] as! [[String: Any]]
    let absent = nodes.first { $0["health"] as? String == "unreachable" }!
    expect(absent["sample"] is NSNull, "失联无样本不补造零值")
    let measured = nodes.first { $0["health"] as? String == "fresh" }!
    let measuredSample = measured["sample"] as! [String: Any]
    expect(measuredSample["cpu_percent"] is NSNull, "单点CPU未形成差分时保持未知")
    expect((measuredSample["collector_error_count"] as? Int) == 1, "仅保留采集错误数量，不导出路径与错误原文")
    var tampered = envelope; var changed = payload; changed["created_at"] = 999; tampered["payload"] = changed
    rejects("修改诊断内容必须导致摘要核对失败") { _ = try DiagnosticPackage.verify(data: JSONSerialization.data(withJSONObject: tampered)) }
    rejects("未知信封字段不能通过校验") { var value = envelope; value["secret"] = "unexpected"; _ = try DiagnosticPackage.verify(data: JSONSerialization.data(withJSONObject: value)) }
    rejects("无效生成时间不能输出诊断") { _ = try DiagnosticPackage(appVersion: "0.26.0", build: "30", capabilities: admin, catalog: nil, modes: [], tasks: [], readings: readings, inspection: inspection, now: Date(timeIntervalSince1970: .infinity)) }
    rejects("重复节点不能混合别名和指标") { _ = try DiagnosticPackage(appVersion: "0.26.0", build: "30", capabilities: admin, catalog: nil, modes: [], tasks: [], readings: [readings[0], readings[0]], inspection: inspection, now: now) }
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("spark-diagnostic-" + UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: directory) }
    let target = directory.appendingPathComponent("diagnostic.json")
    try package.write(to: target)
    let readback = try Data(contentsOf: target)
    expect(readback == data, "诊断文件完整写入且独立读回一致")
    let permissions = try FileManager.default.attributesOfItem(atPath: target.path)[.posixPermissions] as? Int
    expect(permissions == 0o600, "诊断文件创建即为私有权限")
    rejects("导出不能覆盖已有文件") { try package.write(to: target) }
    let link = directory.appendingPathComponent("link.json")
    try FileManager.default.createSymbolicLink(at: link, withDestinationURL: target)
    rejects("导出不能跟随符号链接覆盖文件") { try package.write(to: link) }
    let journal = SubmissionJournal(directory: directory.appendingPathComponent("journal"))
    try FileManager.default.createDirectory(at: journal.directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    try journal.saveOperation(operation)
    let pending = try journal.loadPending()
    expect(pending == .operation(operation), "诊断原请求可跨主记录重读")
    let unseen = try DiagnosticPackage(appVersion: "0.26.0", build: "30", capabilities: admin, catalog: nil, modes: nil, tasks: [],
                                      readings: [DiagnosticNodeReading(id: "unseen", sample: nil, receivedAt: nil, cpuPercent: nil, collectionFailed: false)], inspection: inspection, now: now)
    let unseenEnvelope = try JSONSerialization.jsonObject(with: unseen.encoded()) as! [String: Any]
    let unseenPayload = unseenEnvelope["payload"] as! [String: Any], unseenNodes = unseenPayload["nodes"] as! [[String: Any]]
    expect(unseenNodes.first?["health"] as? String == "unknown", "尚未收到首个样本且无失败事实时不得标为不可达")
    rejects("诊断结果不能拼接另一认证身份的能力快照") { _ = try DiagnosticPackage(appVersion: "0.26.0", build: "30", capabilities: changedIdentity, catalog: nil, modes: nil, tasks: [], readings: [], inspection: inspection, now: now) }
    var missingNetwork = source, resource = source["resources"] as! [String: Any]
    resource.removeValue(forKey: "network"); missingNetwork["resources"] = resource
    let missingSample = try DeviceSample.decode(JSONSerialization.data(withJSONObject: missingNetwork))
    let noNetwork = try DiagnosticPackage(appVersion: "0.26.0", build: "30", capabilities: admin, catalog: nil, modes: nil, tasks: [],
                                         readings: [DiagnosticNodeReading(id: "missing", sample: missingSample, receivedAt: 106, cpuPercent: 50, collectionFailed: false)], inspection: inspection, now: now)
    let noNetworkEnvelope = try JSONSerialization.jsonObject(with: noNetwork.encoded()) as! [String: Any]
    let noNetworkPayload = noNetworkEnvelope["payload"] as! [String: Any], noNetworkNodes = noNetworkPayload["nodes"] as! [[String: Any]]
    let noNetworkSample = noNetworkNodes[0]["sample"] as! [String: Any]
    expect(noNetworkSample["network"] is NSNull, "缺失网卡采集必须为未知，不能导出为确定零网口")
    expect(text.contains("3.12.3") && text.contains("28.3.3"), "必要环境版本应从受限字段导出，不能丢掉Python与Docker版本")
    rejects("只读重试仍拒绝无效当前时间") { try operation.validateForRetry(identity: operation.identity, now: Date(timeIntervalSince1970: .infinity)) }
    let catalogRaw: [String: Any] = ["registry_revision": 4,
        "nodes": ["SECRET_NODE": ["label": "SECRET_LABEL", "role": "spark", "online": true, "memory_gib": 120, "sampled_at": 105]],
        "services": ["SECRET_SERVICE": ["label": "SECRET_LABEL", "node": "SECRET_NODE", "members": ["SECRET_NODE": "SECRET_ENGINE"],
                                       "allocations": ["SECRET_NODE": 10], "state": "running", "protected": true, "actions": ["start"], "depends_on": [], "driver": "SECRET_DRIVER"]]]
    let catalog = try decoder.decode(ServiceCatalog.self, from: JSONSerialization.data(withJSONObject: catalogRaw))
    let modeRaw: [String: Any] = ["id": "SECRET_MODE", "name": "SECRET_NAME", "description": "SECRET_DESCRIPTION", "scope": ["SECRET_NODE"], "desired": ["SECRET_SERVICE": "running"], "revision": 3, "catalog_revision": 4, "extra": "SECRET_EXTRA"]
    let mode = try decoder.decode(ModeRevision.self, from: JSONSerialization.data(withJSONObject: modeRaw))
    let complete = try DiagnosticPackage(appVersion: "SECRET_VERSION", build: "SECRET_BUILD", capabilities: admin, catalog: catalog, modes: [mode], tasks: [], readings: readings, inspection: inspection, now: now)
    let completeText = String(decoding: try complete.encoded(), as: UTF8.self)
    expect(!completeText.contains("SECRET") && complete.catalogIncluded && complete.modesIncluded, "完整配置摘要也只导出临时编号、关系、保护状态和修订")
    var invalidSource = source, invalidResource = source["resources"] as! [String: Any]
    invalidResource["gpu"] = ["utilization_percent": 101, "temperature_c": -1, "power_w": -1]
    invalidSource["resources"] = invalidResource
    let invalidSample = try DeviceSample.decode(JSONSerialization.data(withJSONObject: invalidSource))
    let bounded = try DiagnosticPackage(appVersion: "0.26.0", build: "30", capabilities: admin, catalog: nil, modes: nil, tasks: [],
                                       readings: [DiagnosticNodeReading(id: "invalid", sample: invalidSample, receivedAt: 106, cpuPercent: .nan, collectionFailed: false)], inspection: inspection, now: now)
    let boundedEnvelope = try JSONSerialization.jsonObject(with: bounded.encoded()) as! [String: Any]
    let boundedPayload = boundedEnvelope["payload"] as! [String: Any], boundedNodes = boundedPayload["nodes"] as! [[String: Any]]
    let boundedSample = boundedNodes[0]["sample"] as! [String: Any]
    expect(boundedSample["gpu_percent"] is NSNull && boundedSample["temperature_c"] is NSNull && boundedSample["cpu_percent"] is NSNull, "负数、非有限和超范围指标保持未知")
    let stale = try DiagnosticPackage(appVersion: "0.26.0", build: "30", capabilities: admin, catalog: nil, modes: nil, tasks: [], readings: readings, inspection: inspection, now: Date(timeIntervalSince1970: 200))
    let staleText = String(decoding: try stale.encoded(), as: UTF8.self)
    expect(staleText.contains(#""health":"stale""#), "旧指标保留过期状态，不能伪装实时")
    let fullLocal = (0..<32).map { DiagnosticNodeReading(id: "local-\($0)", sample: nil, receivedAt: nil, cpuPercent: nil, collectionFailed: false) }
    let separate = try DiagnosticPackage(appVersion: "0.26.0", build: "30", capabilities: admin, catalog: catalog, modes: [mode], tasks: [], readings: fullLocal, inspection: inspection, now: now)
    expect(separate.nodeCount == 32, "32台本机连接与独立目录节点不能合并计数或超出伪上限")
    let separateEnvelope = try JSONSerialization.jsonObject(with: separate.encoded()) as! [String: Any]
    let separatePayload = separateEnvelope["payload"] as! [String: Any], separateConfiguration = separatePayload["configuration"] as! [String: Any]
    let directoryNodes = separateConfiguration["nodes"] as! [[String: Any]], directoryServices = separateConfiguration["services"] as! [[String: Any]]
    expect(directoryNodes[0]["node"] as? String == "C1" && directoryServices[0]["node"] as? String == "C1", "目录节点使用独立C编号，不能假定与本机连接N编号指向同一台设备")
    func exportedRole(_ role: String) throws -> String? {
        var value = catalogRaw, nodes = value["nodes"] as! [String: [String: Any]]
        nodes["SECRET_NODE"]!["role"] = role; value["nodes"] = nodes
        let catalog = try decoder.decode(ServiceCatalog.self, from: JSONSerialization.data(withJSONObject: value))
        let package = try DiagnosticPackage(appVersion: "0.26.0", build: "30", capabilities: admin, catalog: catalog, modes: [], tasks: [], readings: [], inspection: inspection, now: now)
        let envelope = try JSONSerialization.jsonObject(with: package.encoded()) as! [String: Any]
        let payload = envelope["payload"] as! [String: Any], configuration = payload["configuration"] as! [String: Any]
        return (configuration["nodes"] as! [[String: Any]])[0]["role"] as? String
    }
    let guardRole = try exportedRole("guard"), unknownRole = try exportedRole("SECRET_ROLE")
    expect(guardRole == "guard", "合法保护节点guard角色不能丢失为未知")
    expect(unknownRole == "unknown", "未来未知角色仍保持固定unknown，不复制自由文本")
}
