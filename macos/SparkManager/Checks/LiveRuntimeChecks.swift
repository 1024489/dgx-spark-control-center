import Foundation
import SparkCore

@MainActor
func runLiveRuntimeReadback(node: NodeConnection) async throws {
    let client = ManagementClient(node: node)
    let caps: ControllerCapabilities = try await client.call("system.capabilities")
    guard caps.runtimeVerifications == true, caps.verifyRecipeRuntime == false, !caps.executeModes, caps.deployModels == false else { throw ValidationError("本次只读验收要求运行时、模式和部署执行关闭") }
    let tasks: [ManagedTask] = try await client.call("tasks.list", ["limit": .int(100)])
    var reports: [String: RPCValue] = [:], versions = Set<Int>()
    for listed in tasks where listed.action == "verify_recipe_runtime" {
        let task: ManagedTask = try await client.call("tasks.get", ["task_id": .string(listed.id)])
        guard task.id == listed.id, task.actor == listed.actor, task.payload == listed.payload, task.idemKey == listed.idemKey else { throw ValidationError("原运行时任务身份变化") }
        let value: RecipeRuntimeTaskResult = try await client.call("tasks.result", ["task_id": .string(task.id)])
        let recipe: ModelRecipe = try await client.call("recipes.get", ["recipe_id": .string(value.plan.recipeId), "revision": .int(value.plan.revision)])
        try value.plan.validateHistory(recipe: recipe)
        guard let result = try value.validatedResult(for: task) else { throw ValidationError("原运行时任务缺少完成报告") }
        if caps.runtimeRecoveryRequests == true {
            let params: [String: RPCValue] = ["task_id": .string(task.id), "control_generation": .string(value.plan.controlGeneration), "key": .string("native-read-" + UUID().uuidString)]
            let lookup: RuntimeRecoveryLookup = try await client.call("recipes.runtime.recovery.find", params)
            guard lookup.recovery == nil, !lookup.withdrawn else { throw ValidationError("未使用查询编号意外关联了另一恢复请求") }
        }
        versions.insert(result.version)
        reports[task.id] = .object(["version": .int(result.version), "revision": .int(result.revision), "outcome": .string(result.outcome), "status": .string(task.status),
            "raw_failed_nodes": .array(result.nodes.filter { $0.value.value?.status == "failed" }.keys.sorted().map(RPCValue.string)),
            "dependency_passed_nodes": .array((result.dependencyChecks ?? [:]).filter { $0.value.status == "passed" }.keys.sorted().map(RPCValue.string)),
            "model_loaded": .bool(result.modelLoaded), "deployable": .bool(result.deployable), "expired_now": .bool(result.isExpired())])
    }
    guard reports.count >= 2, versions == [1, 2] else { throw ValidationError("缺少原规则1/2的真实运行时历史") }
    let fresh: ControllerCapabilities = try await client.call("system.capabilities")
    let after: [ManagedTask] = try await client.call("tasks.list", ["limit": .int(100)])
    guard fresh.identity == caps.identity, fresh.serverVersion == caps.serverVersion, fresh.verifyRecipeRuntime == false, !fresh.executeModes, fresh.deployModels == false,
          Set(after.map(\.id)) == Set(tasks.map(\.id)) else { throw ValidationError("只读验收期间身份、能力或任务目录变化") }
    let directory = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0].appendingPathComponent("SparkManager")
    let proof: [String: RPCValue] = ["scope": .string("native_readonly_runtime_contracts"), "gui": .bool(false), "submitted": .bool(false), "server_version": .string(caps.serverVersion), "recovery_lookup_available": .bool(caps.runtimeRecoveryRequests == true), "reports": .object(reports)]
    let path = directory.appendingPathComponent("native-runtime-readback-" + UUID().uuidString + ".local.json")
    let encoder = JSONEncoder(); encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    try encoder.encode(proof).write(to: path, options: .atomic)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: path.path)
    print("原生实连读取通过：\(reports.count)份运行时原报告，规则1/2及原节点意图匹配；未提交任务。记录：" + path.path)
}
