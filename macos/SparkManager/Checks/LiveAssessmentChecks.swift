import Foundation
import SparkCore

@MainActor
func runLiveAssessmentChecks(node: NodeConnection) async throws {
    let client = ManagementClient(node: node)
    let caps: ControllerCapabilities = try await client.call("system.capabilities")
    guard caps.modelAssessments == true, !caps.executeModes, caps.deployModels == false else { throw ValidationError("实连读取要求平台检查已接入且设备执行关闭") }
    let recipes: [ModelRecipe] = try await client.call("recipes.list")
    var reports: [String: RPCValue] = [:]
    var rules: Set<Int> = []
    for recipe in recipes {
        let summaries: [RecipeAssessmentSummary] = try await client.call("recipes.assessments", ["recipe_id": .string(recipe.id), "revision": .int(recipe.revision)])
        guard !summaries.isEmpty, Set(summaries.map(\.taskId)).count == summaries.count else { throw ValidationError("实际配方平台历史缺失或重复") }
        for summary in summaries {
            try summary.validate(recipe: recipe)
            guard summary.status == "succeeded" else { continue }
            let task: ManagedTask = try await client.call("tasks.get", ["task_id": .string(summary.taskId)])
            let value: RecipeAssessmentTaskResult = try await client.call("tasks.result", ["task_id": .string(summary.taskId)])
            try value.plan.validateHistory(recipe: recipe)
            guard task.status == "succeeded", let result = try value.validatedResult(for: task), result.baselineTaskId == summary.baselineTaskId,
                  result.report.outcome == summary.outcome else { throw ValidationError("平台历史与原任务结果不符") }
            rules.insert(result.report.rulesVersion)
            reports[task.id] = .object(["recipe_id": .string(recipe.id), "service_id": .string(recipe.serviceId), "revision": .int(recipe.revision),
                "rules_version": .int(result.report.rulesVersion), "outcome": .string(result.report.outcome), "nodes": .int(result.runtimes.count),
                "runtime_hashes_verified": .bool(true), "deployable": .bool(result.deployable), "expired_now": .bool(result.isExpired())])
        }
    }
    guard recipes.count >= 3, reports.count >= 6, rules == [1, 2] else { throw ValidationError("当前验收缺少三项配方及新旧规则历史") }
    let fresh: ControllerCapabilities = try await client.call("system.capabilities")
    guard fresh.identity == caps.identity, fresh.serverVersion == caps.serverVersion, !fresh.executeModes, fresh.deployModels == false else { throw ValidationError("验收期间身份或设备执行状态改变") }
    let proof: [String: RPCValue] = ["scope": .string("formal_rpc"), "gui": .bool(false), "server_version": .string(caps.serverVersion), "reports": .object(reports)]
    let directory = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0].appendingPathComponent("SparkManager")
    let path = directory.appendingPathComponent("native-assessments-0.13-readback.local.json")
    let encoder = JSONEncoder(); encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    try encoder.encode(proof).write(to: path, options: .atomic)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: path.path)
    print("原生平台历史实连读取通过：\(recipes.count)项配方、\(reports.count)份规则1/2报告；节点内容摘要与Python最终确认一致，未提交任务。")
}
