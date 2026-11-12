import Foundation
import SparkCore

private func modelValidationTaskStatus(_ value: String) -> String {
    ["queued": "等待执行", "checking": "检查条件", "waiting_drain": "等待排空", "running": "正在执行", "verifying": "验证结果", "succeeded": "已完成", "failed": "失败", "cancelled": "已取消", "rolling_back": "恢复中", "rolled_back": "已恢复", "needs_attention": "需要核查"][value] ?? value
}

func checkLiveModelValidationHistory(node: NodeConnection) async throws {
    let client = ManagementClient(node: node)
    let caps: ControllerCapabilities = try await client.call("system.capabilities")
    guard caps.modelVerifications == true else { throw ValidationError("管理服务尚不支持GPU历史查询") }
    let before: [ManagedTask] = try await client.call("tasks.list", ["limit": .int(100)])
    let tasks = before.filter { $0.action == "verify_recipe_model" }
    guard !tasks.isEmpty else { throw ValidationError("没有正式GPU任务，不能把空列表当实连验收") }
    var receipts: [[String: RPCValue]] = []
    for listed in tasks {
        guard case let .string(recipeID)? = listed.payload["recipe_id"], case let .int(revision)? = listed.payload["revision"] else { throw ValidationError("原GPU任务缺少配方引用") }
        let recipe: ModelRecipe = try await client.call("recipes.get", ["recipe_id": .string(recipeID), "revision": .int(revision)])
        let task: ManagedTask = try await client.call("tasks.get", ["task_id": .string(listed.id)])
        let values: [String: RPCValue] = try await client.call("tasks.result", ["task_id": .string(listed.id)])
        guard task.id == listed.id, task.actor == listed.actor, task.idemKey == listed.idemKey, task.payload == listed.payload else { throw ValidationError("原GPU任务身份已变化") }
        let history = try ModelValidationHistory(task: task, checkpoints: values, recipe: recipe)
        if task.status == "needs_attention" {
            let received = Date()
            let recovery = try OperationSubmission(recoveryOfModel: history, identity: caps.identity, controller: node, receivedAt: received, now: received)
            let expected = caps.modelRecoveryRequests == true && caps.recoverRecipeModel == true && caps.role == "admin"
            guard recovery.permitsSubmit(caps) == expected, recovery.action.recoveryNamespace == "recipes.model",
                  recovery.payload["task_id"] == .string(task.id), recovery.payload["control_generation"] == .string(history.plan.controlGeneration) else { throw ValidationError("实际独立GPU恢复能力或原代际参数不符") }
            print("原生GPU恢复能力及原任务参数已核对；未保存或提交恢复请求。")
        }
        receipts.append(["task_id": .string(task.id), "status": .string(task.status), "identity": .string(caps.identity), "checkpoints": .object(values), "has_report": .bool(history.report != nil), "has_probe_intent": .bool(history.hasProbeIntent)])
        print("原生GPU历史实连：" + task.id + " · " + modelValidationTaskStatus(task.status) + (history.report == nil ? " · 无完成报告" : " · 原报告已核对"))
    }
    let after: [ManagedTask] = try await client.call("tasks.list", ["limit": .int(100)])
    let finalCaps: ControllerCapabilities = try await client.call("system.capabilities")
    guard Set(before.map(\.id)) == Set(after.map(\.id)), finalCaps.identity == caps.identity, finalCaps.serverVersion == caps.serverVersion else { throw ValidationError("历史读取期间任务集合或管理身份发生变化") }
    let directory = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0].appendingPathComponent("SparkManager")
    let target = directory.appendingPathComponent("native-model-history-" + UUID().uuidString + ".local.json")
    let encoder = JSONEncoder(); encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    try encoder.encode(receipts).write(to: target, options: .atomic)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: target.path)
    print("GPU历史实连读取完成：\(tasks.count)项，任务集合不变；证据：" + target.lastPathComponent)
}
