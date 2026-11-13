import Foundation
import SparkCore

func storageCaps(_ role: String = "admin", actions: [String] = ["cleanup_backup"], enabled: Bool = true) throws -> ControllerCapabilities {
    try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "s", "ok": true, "result": ["protocol_version": 1, "server_version": "0.24.0", "identity": "uid:501", "role": role, "author_modes": false, "execute_modes": false, "inspect": true, "storage": enabled, "storage_task_actions": actions]]), requestID: "s")
}
func storageItem(_ id: String = String(repeating: "a", count: 32), seq: Int = 2) -> [String: RPCValue] {
    ["backup_id": .string(id), "seq": .int(seq), "bytes": .int(100), "sha256": .string(String(repeating: "b", count: 64)), "created_at": .int(100), "state": .string("available")]
}
func storagePlan() -> [String: RPCValue] {
    ["schema_version": .int(1), "backup_id": .string(String(repeating: "a", count: 32)), "sha256": .string(String(repeating: "b", count: 64)), "bytes": .int(100),
     "file_identity": .array([.int(1), .int(2), .int(100), .int(4), .int(5)]), "directory_identity": .array([.int(1), .int(3)]),
     "retained_backup_id": .string(String(repeating: "c", count: 32)), "retained_backup": .object(["backup_id": .string(String(repeating: "c", count: 32)), "sha256": .string(String(repeating: "d", count: 64)), "file_identity": .array([.int(1), .int(8), .int(200), .int(4), .int(5)])]),
     "references": .array([]), "reasons": .array([]), "eligible": .bool(true), "plan_sha256": .string("e041d69eba3dfb00546f780250f712526fca3a8ee101e819e1a082d8fe1265a5"), "checked_at": .number(100)]
}
func storageChecks() throws {
    let summaryRaw: [String: RPCValue] = ["schema_version": .int(1), "scope": .string("controller_managed_backups"), "filesystem": .object(["total_bytes": .int(1000), "free_bytes": .int(300)]), "registered_backups": .int(2), "available_backup_bytes": .int(200), "complete": .bool(false), "uncovered": .array(["model_weights", "docker_images", "node_logs", "node_caches", "offline_restore_copies"].map(RPCValue.string))]
    let summary = try StorageSummary(raw: summaryRaw)
    expect(summary.freeBytes == 300 && !summary.complete && summary.uncovered.contains("model_weights"), "存储容量明确统计范围和未覆盖类别")
    for (key, value) in [("schema_version", RPCValue.int(2)), ("scope", .string("entire_nodes")), ("registered_backups", .int(-1)), ("complete", .int(1)), ("filesystem", .object(["total_bytes": .int(1), "free_bytes": .int(2)]))] {
        var bad = summaryRaw; bad[key] = value
        rejects("容量拒绝未知范围及无效值："+key) { _ = try StorageSummary(raw: bad) }
    }
    let item = try StorageArtifact(raw: storageItem())
    let page = try StoragePage(raw: ["schema_version": .int(1), "items": .array([.object(item.raw)]), "next_before": .int(2)])
    try page.validate(limit: 50, before: 3)
    rejects("存储分页不允许越过原游标") { try page.validate(limit: 50, before: 2) }
    rejects("存储列表不能重复") { _ = try StoragePage(raw: ["schema_version": .int(1), "items": .array([.object(item.raw), .object(item.raw)]), "next_before": .null]) }
    for (key, value) in [("state", RPCValue.string("healthy")), ("bytes", .int(0)), ("seq", .bool(true)), ("created_at", .number(.infinity)), ("backup_id", .string("../other"))] {
        var bad = item.raw; bad[key] = value
        rejects("归档状态和身份不可推测："+key) { _ = try StorageArtifact(raw: bad) }
    }
    let raw = storagePlan(), plan = try StorageCleanupPlan(raw: raw)
    var substituted = raw
    substituted["retained_backup_id"] = .string(String(repeating: "f", count: 32))
    if case var .object(retained)? = substituted["retained_backup"] { retained["backup_id"] = substituted["retained_backup_id"]; substituted["retained_backup"] = .object(retained) }
    rejects("保留证据变更不能继续使用原预览指纹") { _ = try StorageCleanupPlan(raw: substituted) }
    try plan.validate(artifact: item)
    expect(plan.eligible && plan.bytes == 100 && plan.retainedBackupId != plan.backupId, "可清理预览绑定原文件且保留另一份备份")
    for (key, value) in [("retained_backup_id", RPCValue.string(item.id)), ("file_identity", .array([.int(1)])), ("directory_identity", .null), ("references", .array([.object(["kind": .string("backup_operation"), "task_id": .string(String(repeating: "f", count: 32))])])), ("reasons", .array([.string("latest_backup")])), ("plan_sha256", .string("bad")), ("checked_at", .bool(true))] {
        var bad = raw; bad[key] = value
        rejects("可清理计划拒绝不一致证据："+key) { _ = try StorageCleanupPlan(raw: bad) }
    }
    var blocked = raw; blocked["eligible"] = .bool(false); blocked["reasons"] = .array([.string("referenced")]); blocked["references"] = .array([.object(["kind": .string("recent_download"), "protected_until": .number(220)])])
    blocked["plan_sha256"] = .string("209d0eef67bb4457ad7110428efa5b5560d902afec55f75c3bd20bd908526b3a")
    let blockedPlan = try StorageCleanupPlan(raw: blocked)
    expect(blockedPlan.eligible == false, "近期下载作为明确阻止原因展示")
    var fractional = blocked; fractional["references"] = .array([.object(["kind": .string("recent_download"), "protected_until": .number(220.125)])]); fractional["plan_sha256"] = .string("ea5e7fddb76800a01f5daf3095f2404b76a4329668ad361b22cbd6f5ab28372d")
    let fractionalPlan = try StorageCleanupPlan(raw: fractional)
    expect(!fractionalPlan.eligible, "指纹按Python规则核对含小数的保护时间")
    let received = Date(timeIntervalSince1970: 1000)
    let operation = try OperationSubmission(cleanup: plan, artifact: item, identity: "uid:501", controller: node(), receivedAt: received, now: received)
    expect(operation.action == .cleanupBackup && operation.payload["checked_at"] == .int(100), "清理提交保留服务端原确认时间并统一数值表示")
    rejects("任意参数构造不能绕过清理预览") { _ = try OperationSubmission(action: .cleanupBackup, payload: operation.payload, identity: operation.identity, controller: node()) }
    rejects("过期预览不得新建清理请求") { _ = try OperationSubmission(cleanup: plan, artifact: item, identity: operation.identity, controller: node(), receivedAt: received, now: received.addingTimeInterval(121)) }
    rejects("阻止清理的计划不能提交") { _ = try OperationSubmission(cleanup: StorageCleanupPlan(raw: blocked), artifact: item, identity: operation.identity, controller: node(), receivedAt: received, now: received) }
    let adminCaps = try storageCaps()
    expect(operation.permitsSubmit(adminCaps) && operation.permitsWithdrawal(adminCaps), "清理明确管理员能力支持统一提交和撤回未受理意图")
    for caps in [try storageCaps("viewer"), try storageCaps("operator"), try storageCaps(actions: []), try storageCaps(enabled: false), try backupCaps()] {
        expect(!operation.permitsSubmit(caps) && !operation.permitsWithdrawal(caps), "旧服务或缺清理能力不可写")
    }
    try operation.validateStoragePreview(plan)
    var changed = raw; changed["plan_sha256"] = .string(String(repeating: "f", count: 64))
    rejects("未受理重试不跟随变化后的清理计划") { try operation.validateStoragePreview(StorageCleanupPlan(raw: changed)) }
    let folder = FileManager.default.temporaryDirectory.appendingPathComponent("storage-journal-"+UUID().uuidString)
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700]); defer { try? FileManager.default.removeItem(at: folder) }
    let journal = SubmissionJournal(directory: folder); try journal.saveOperation(operation)
    let restored = try SubmissionJournal(directory: folder).loadPending()
    expect(restored == .operation(operation), "清理重开仍是原请求键和原指纹")
    func task(_ status: String = "succeeded") throws -> ManagedTask {
        try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "s", "ok": true, "result": ["id": String(repeating: "f", count: 32), "actor": operation.identity, "idem_key": operation.key, "action": operation.action.rawValue, "created_at": 1000, "status": status, "payload": JSONSerialization.jsonObject(with: JSONEncoder().encode(operation.payload))]]), requestID: "s")
    }
    var report: [String: RPCValue] = ["backup_id": operation.payload["backup_id"]!, "sha256": operation.payload["sha256"]!, "removed_bytes": .int(100), "device_operations": .bool(false), "reconciled": .bool(true), "state": .string("removed")]
    let result = try StorageCleanupOutcome(task: task(), checkpoints: ["storage_intent": .object(raw), "storage_cleanup": .object(report)])
    expect(result.removedBytes == 100 && result.reconciled, "成功报告核对原意图并区分中断补记")
    rejects("未成功任务不得展示已删除") { _ = try StorageCleanupOutcome(task: task("needs_attention"), checkpoints: ["storage_intent": .object(raw), "storage_cleanup": .object(report)]) }
    report["removed_bytes"] = .int(200)
    rejects("报告字节数不能冒用其他归档") { _ = try StorageCleanupOutcome(task: task(), checkpoints: ["storage_intent": .object(raw), "storage_cleanup": .object(report)]) }
}

func storageTimingChecks() async throws {
    var now = Date(timeIntervalSince1970: 1000)
    let item = try StorageArtifact(raw: storageItem()), plan = try StorageCleanupPlan(raw: storagePlan())
    let preview = try await StorageCleanupPlan.read(artifact: item, fetch: { now = now.addingTimeInterval(90); return plan }, now: { now })
    expect(preview.requestStartedAt.timeIntervalSince1970 == 1000, "清理预览的确认窗口包含RPC读取耗时")
    rejects("90秒预览结束后不能重新获得完整120秒") { _ = try OperationSubmission(cleanup: preview.plan, artifact: item, identity: "uid:501", controller: node(), receivedAt: preview.requestStartedAt, now: now.addingTimeInterval(31)) }
    do {
        _ = try await StorageCleanupPlan.read(artifact: item, fetch: { now = now.addingTimeInterval(121); return plan }, now: { now })
        expect(false, "超过确认窗口的预览响应不能用于提交")
    } catch { expect(true, "耗时预览响应已被拒绝") }
}
