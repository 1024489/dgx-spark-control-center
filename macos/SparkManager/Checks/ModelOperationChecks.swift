import Foundation
import SparkCore
import Darwin

func checkModelOperationContracts() throws {
    let fixture = try JSONSerialization.jsonObject(with: Data(modelValidationFixtureJSON.utf8)) as! [String: Any]
    func decode<T: Decodable>(_ value: Any, as type: T.Type) throws -> T {
        try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "model-operation", "ok": true, "result": value]), requestID: "model-operation")
    }
    let values = fixture["checkpoints"] as! [String: Any]
    let recipe: ModelRecipe = try decode(fixture["recipe"]!, as: ModelRecipe.self)
    let plan: ModelValidationPlan = try decode(values["model-plan"]!, as: ModelValidationPlan.self)
    let now = Date(timeIntervalSince1970: plan.expiresAt - 30)
    let operation = try OperationSubmission(model: plan, recipe: recipe, catalogRevision: recipe.source.registryRevision, runtimeTaskID: plan.runtimeTaskId, identity: "admin", controller: node(), receivedAt: now, now: now)
    expect(operation.action == .verifyRecipeModel && operation.payload == plan.payload && operation.modelPlanVersion == 1, "GPU统一提交绑定原父任务和独立计划版本")
    try operation.validateModelPreview(plan, recipe: recipe, now: now)
    rejects("GPU不得绕过预览直接构造") { _ = try OperationSubmission(action: .verifyRecipeModel, payload: plan.payload, identity: "admin", controller: node()) }
    rejects("GPU确认过期不得生成新提交") { _ = try OperationSubmission(model: plan, recipe: recipe, catalogRevision: recipe.source.registryRevision, runtimeTaskID: plan.runtimeTaskId, identity: "admin", controller: node(), receivedAt: now.addingTimeInterval(-121), now: now) }
    rejects("GPU父证据过期不得重发") { try operation.validateModelPreview(plan, recipe: recipe, now: Date(timeIntervalSince1970: plan.expiresAt + 1)) }
    rejects("GPU不能绑定其他父导入任务") { _ = try OperationSubmission(model: plan, recipe: recipe, catalogRevision: recipe.source.registryRevision, runtimeTaskID: "other", identity: "admin", controller: node(), receivedAt: now, now: now) }
    rejects("GPU不能跟随新目录") { try operation.validateCatalogRevision(recipe.source.registryRevision + 1) }
    var caps: [String: Any] = ["protocol_version": 1, "server_version": "0.17.0", "identity": "admin", "role": "admin", "author_modes": false, "execute_modes": false, "inspect": true,
        "control_generation": NSNull(), "model_verifications": true, "verify_recipe_model": true, "model_recovery_requests": true, "recover_recipe_model": true]
    let enabled: ControllerCapabilities = try decode(caps, as: ControllerCapabilities.self)
    expect(operation.permitsSubmit(enabled), "GPU提交使用独立能力，不依赖模式或CPU开关")
    caps["verify_recipe_model"] = false
    let closed: ControllerCapabilities = try decode(caps, as: ControllerCapabilities.self)
    expect(!operation.permitsSubmit(closed) && operation.permitsWithdrawal(closed), "GPU关闭后仍可撤销尚未受理的原请求")
    caps["verify_recipe_model"] = true; caps["role"] = "viewer"
    let changed: ControllerCapabilities = try decode(caps, as: ControllerCapabilities.self)
    expect(!operation.permitsSubmit(changed), "GPU权限降级后不得重发")
    var changedPlanDocument = values["model-plan"] as! [String: Any]; changedPlanDocument["control_generation"] = "other"
    rejects("GPU原预览代际变化后不得重发") { let value: ModelValidationPlan = try decode(changedPlanDocument, as: ModelValidationPlan.self); try operation.validateModelPreview(value, recipe: recipe, now: now) }
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: directory) }
    let journal = SubmissionJournal(directory: directory)
    try journal.saveOperation(operation)
    let reopened = try SubmissionJournal(directory: directory).loadPending(expected: .operation(operation))
    expect(reopened.key == operation.key && reopened.payload == operation.payload && reopened.action == .verifyRecipeModel, "GPU主记录重开保留原编号和全部请求")
    try journal.clearPending(.operation(operation))

    var task = fixture["task"] as! [String: Any], pendingValues = values
    task["status"] = "needs_attention"
    for key in ["model-result", "model-node:probe", "model-intent:open", "model-node:open", "model-entry-restored"] { pendingValues.removeValue(forKey: key) }
    let managed: ManagedTask = try decode(task, as: ManagedTask.self)
    let checkpoints: [String: RPCValue] = try decode(pendingValues, as: [String: RPCValue].self)
    let history = try ModelValidationHistory(task: managed, checkpoints: checkpoints, recipe: recipe)
    let later = Date(timeIntervalSince1970: plan.expiresAt + 1000)
    let recovery = try OperationSubmission(recoveryOfModel: history, identity: "admin", controller: node(), receivedAt: later, now: later)
    expect(recovery.permitsSubmit(enabled), "模式关闭且模式代际为空时仍可按原GPU任务申请恢复")
    expect(recovery.action == .recoverRecipeModel && recovery.action.recoveryNamespace == "recipes.model", "GPU恢复走专用原任务通道")
    expect(recovery.parameters == ["key": .string(recovery.key), "task_id": .string(managed.id), "control_generation": .string(plan.controlGeneration)], "GPU恢复仅携带原任务和原代际，不重新加载")
    try recovery.validateCatalogRevision(nil)
    rejects("GPU恢复不得任意构造") { _ = try OperationSubmission(action: .recoverRecipeModel, payload: recovery.payload, identity: "admin", controller: node()) }
    let receipt: [String: Any] = ["actor": "admin", "request_key": recovery.key, "task_id": managed.id, "generation": plan.controlGeneration, "status": "queued", "at": later.timeIntervalSince1970]
    let accepted: RuntimeRecoveryReceipt = try decode(receipt, as: RuntimeRecoveryReceipt.self)
    try recovery.validateRecoveryReceipt(accepted)
    let lookup: RuntimeRecoveryLookup = try decode(["recovery": receipt, "withdrawn": false], as: RuntimeRecoveryLookup.self)
    try lookup.validate(operation: recovery)
    expect(lookup.isAccepted, "GPU恢复已受理不等于原GPU任务完成")
    var wrong = receipt; wrong["task_id"] = "other"
    rejects("GPU恢复回执不得串任务") { let value: RuntimeRecoveryReceipt = try decode(wrong, as: RuntimeRecoveryReceipt.self); try recovery.validateRecoveryReceipt(value) }
    try journal.saveOperation(recovery)
    let recovered = try SubmissionJournal(directory: directory).loadPending(expected: .operation(recovery))
    expect(recovered.key == recovery.key && recovered.parameters == recovery.parameters, "GPU恢复请求共用主槽位并持久原编号")
    let failedDirectory = directory.appendingPathComponent("failed-sync")
    try FileManager.default.createDirectory(at: failedDirectory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    var attempts = 0
    let uncertain = SubmissionJournal(directory: failedDirectory, syncDirectoryDescriptor: { _ in attempts += 1; return -1 })
    rejects("恢复首次rename后目录同步失败不能报告持久成功") { try uncertain.saveOperation(recovery) }
    let readableUncertain = try uncertain.loadPending()
    expect(readableUncertain == .operation(recovery), "目录同步失败后仍能读到原恢复记录")
    var sent = false
    do { try uncertain.confirmPendingDurable(.operation(recovery)); sent = true } catch { }
    expect(!sent && attempts == 2, "可读的恢复记录仍须重新同步成功才能发送")
    var resynced = 0
    let durable = SubmissionJournal(directory: failedDirectory, syncDirectoryDescriptor: { descriptor in resynced += 1; return Darwin.fsync(descriptor) })
    try durable.confirmPendingDurable(.operation(recovery))
    let readableDurable = try durable.loadPending()
    expect(resynced == 1 && readableDurable?.key == recovery.key, "发送前重新同步保留原key和完整请求")
    try durable.clearPending(.operation(recovery))
    rejects("已被另一进程清除的原记录不得重新创建并发送") { try durable.confirmPendingDurable(.operation(recovery)) }
}
