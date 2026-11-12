import Foundation
import SparkCore

func checkRuntimeRecoveryContracts() throws {
    let fixtures = try JSONSerialization.jsonObject(with: Data(runtimeFixturesJSON.utf8)) as! [String: [String: Any]]
    let fixture = fixtures["uni"]!
    func decode<T: Decodable>(_ value: Any, as type: T.Type) throws -> T {
        try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "cleanup", "ok": true, "result": value]), requestID: "cleanup")
    }
    let plan: RecipeRuntimePlan = try decode(fixture["plan"]!, as: RecipeRuntimePlan.self)
    var taskDocument = fixture["task"] as! [String: Any]; taskDocument["status"] = "needs_attention"
    let task: ManagedTask = try decode(taskDocument, as: ManagedTask.self)
    let now = Date(timeIntervalSince1970: plan.expiresAt + 1000)
    let operation = try OperationSubmission(recoveryOf: task, plan: plan, identity: "another-admin", controller: node(), receivedAt: now, now: now)
    expect(operation.action == .recoverRecipeRuntime && operation.identity != task.actor, "管理员可协助清理他人原任务，申请人独立绑定")
    expect(operation.parameters == ["task_id": .string(task.id), "control_generation": .string(plan.controlGeneration), "key": .string(operation.key)], "恢复使用原任务原代际的专用固定RPC参数")
    try operation.validateCatalogRevision(999)
    rejects("恢复不能用任意动作构造绕过原任务检查") { _ = try OperationSubmission(action: .recoverRecipeRuntime, payload: operation.payload, identity: operation.identity, controller: node()) }
    taskDocument["status"] = "succeeded"
    rejects("已完成任务不能发起新清理恢复") { let finished: ManagedTask = try decode(taskDocument, as: ManagedTask.self); _ = try OperationSubmission(recoveryOf: finished, plan: plan, identity: operation.identity, controller: node(), receivedAt: now, now: now) }
    taskDocument["status"] = "needs_attention"; taskDocument["payload"] = ["changed": true]
    rejects("原任务参数与计划不符不能恢复") { let changed: ManagedTask = try decode(taskDocument, as: ManagedTask.self); _ = try OperationSubmission(recoveryOf: changed, plan: plan, identity: operation.identity, controller: node(), receivedAt: now, now: now) }
    rejects("恢复确认过期不生成新编号") { _ = try OperationSubmission(recoveryOf: task, plan: plan, identity: operation.identity, controller: node(), receivedAt: now.addingTimeInterval(-121), now: now) }
    var caps: [String: Any] = ["protocol_version": 1, "server_version": "0.16", "identity": operation.identity, "role": "admin", "author_modes": false, "execute_modes": false, "inspect": true, "runtime_recovery_requests": true, "recover_recipe_runtime": true]
    let allowed: ControllerCapabilities = try decode(caps, as: ControllerCapabilities.self)
    expect(operation.permitsSubmit(allowed), "恢复不依赖原平台有效期、新目录或模式执行")
    caps["recover_recipe_runtime"] = false
    let closed: ControllerCapabilities = try decode(caps, as: ControllerCapabilities.self)
    expect(!operation.permitsSubmit(closed) && operation.permitsWithdrawal(closed), "关闭后仍可查询或撤销原恢复请求")
    let receipt: [String: Any] = ["actor": operation.identity, "request_key": operation.key, "task_id": task.id, "generation": plan.controlGeneration, "status": "queued", "at": now.timeIntervalSince1970]
    let accepted: RuntimeRecoveryReceipt = try decode(receipt, as: RuntimeRecoveryReceipt.self)
    try operation.validateRecoveryReceipt(accepted)
    for change in [["actor": task.actor], ["task_id": "other"], ["request_key": "other"], ["generation": "other"], ["status": "succeeded"]] {
        var changed = receipt; changed.merge(change) { _, new in new }
        rejects("恢复回执必须匹配原申请人、请求、任务、代际和受支持阶段") { let value: RuntimeRecoveryReceipt = try decode(changed, as: RuntimeRecoveryReceipt.self); try operation.validateRecoveryReceipt(value) }
    }
    let contradictory: RuntimeRecoveryLookup = try decode(["recovery": receipt, "withdrawn": true], as: RuntimeRecoveryLookup.self)
    rejects("恢复已受理与已撤销不能同时成立") { try contradictory.validate(operation: operation) }
    let unresolved: RuntimeRecoveryLookup = try decode(["recovery": NSNull(), "withdrawn": false], as: RuntimeRecoveryLookup.self)
    try unresolved.validate(operation: operation)
    expect(unresolved.recovery == nil && !unresolved.withdrawn, "未找到恢复请求不视为撤销或清理完成")
    let withdrawn: RuntimeRecoveryLookup = try decode(["recovery": NSNull(), "withdrawn": true], as: RuntimeRecoveryLookup.self)
    let acceptedLookup: RuntimeRecoveryLookup = try decode(["recovery": receipt, "withdrawn": false], as: RuntimeRecoveryLookup.self)
    expect(!withdrawn.isAccepted && !unresolved.isAccepted && acceptedLookup.isAccepted, "撤销已解决与恢复已受理必须分别传给界面")
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: directory) }
    try SubmissionJournal(directory: directory).saveOperation(operation)
    let recovered = try SubmissionJournal(directory: directory).loadPending(expected: .operation(operation))
    expect(recovered.parameters == operation.parameters && recovered.action == .recoverRecipeRuntime, "清理恢复共用主记录且重开不生成新编号")
}
