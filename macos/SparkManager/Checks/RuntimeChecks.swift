import Foundation
import SparkCore

func checkRuntimeContracts() throws {
    let fixtures = try JSONSerialization.jsonObject(with: Data(runtimeFixturesJSON.utf8)) as! [String: [String: Any]]
    func decode<T: Decodable>(_ value: Any, as type: T.Type) throws -> T {
        try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "r", "ok": true, "result": value]), requestID: "r")
    }
    for name in ["legacy", "uni"] {
        let fixture = fixtures[name]!, document = fixture["plan"] as! [String: Any]
        let recipe: ModelRecipe = try decode(fixture["recipe"]!, as: ModelRecipe.self)
        let plan: RecipeRuntimePlan = try decode(document, as: RecipeRuntimePlan.self)
        let task: ManagedTask = try decode(fixture["task"]!, as: ManagedTask.self)
        let checkpoints: RecipeRuntimeTaskResult = try decode(fixture["checkpoints"]!, as: RecipeRuntimeTaskResult.self)
        let now = Date(timeIntervalSince1970: plan.expiresAt - 60)
        try plan.validate(recipe: recipe, catalogRevision: recipe.source.registryRevision, assessmentTaskID: plan.assessmentTaskId, now: now)
        expect(plan.version == (name == "uni" ? 2 : 1), "原生运行时区分旧四包规则与明确后端规则")
        let report = try checkpoints.validatedResult(for: task)!
        expect(report.outcome == (name == "uni" ? "required_imports_confirmed" : "imports_confirmed"), "原生运行时保留原规则结论")
        expect(!report.modelLoaded && !report.deploymentVerified && !report.deployable, "导入通过不提升模型加载或部署资格")
        if name == "uni" {
            expect(report.nodes["n1"]?.value?.status == "failed" && report.dependencyChecks?["n1"]?.status == "passed", "必需依赖通过与原探针失败同时保留")
            expect(report.dependencyChecks?["n1"]?.optionalUnavailable == ["ray"], "可选Ray不可用明确显示")
        }
        let operation = try OperationSubmission(runtime: plan, recipe: recipe, catalogRevision: recipe.source.registryRevision, assessmentTaskID: plan.assessmentTaskId, identity: task.actor, controller: node(), receivedAt: now, now: now)
        expect(operation.action == .verifyRecipeRuntime && operation.payload["assessment_task_id"] == .string(plan.assessmentTaskId), "运行时统一提交绑定平台原任务")
        try operation.validateRuntimePreview(plan, now: now)
        rejects("运行时不得绕过预览直接构造") { _ = try OperationSubmission(action: .verifyRecipeRuntime, payload: operation.payload, identity: task.actor, controller: node()) }
        rejects("运行时过期确认不得提交") { _ = try OperationSubmission(runtime: plan, recipe: recipe, catalogRevision: recipe.source.registryRevision, assessmentTaskID: plan.assessmentTaskId, identity: task.actor, controller: node(), receivedAt: now.addingTimeInterval(-121), now: now) }
        rejects("平台过期不能因刚打开界面而获得新有效期") { try plan.validate(recipe: recipe, catalogRevision: recipe.source.registryRevision, assessmentTaskID: plan.assessmentTaskId, now: Date(timeIntervalSince1970: plan.expiresAt + 1)) }
        rejects("运行时不能重绑另一平台原任务") { try plan.validate(recipe: recipe, catalogRevision: recipe.source.registryRevision, assessmentTaskID: "other", now: now) }
        rejects("运行时不能跟随新目录") { try operation.validateCatalogRevision(recipe.source.registryRevision + 1) }
        var changed = document; changed["control_generation"] = "owner-other"
        rejects("运行时重发前须重新核对原控制权和完整计划") { let value: RecipeRuntimePlan = try decode(changed, as: RecipeRuntimePlan.self); try operation.validateRuntimePreview(value, now: now) }
        changed = document; changed["revision"] = recipe.revision + 1
        rejects("运行时预览不得重绑配方修订") { let value: RecipeRuntimePlan = try decode(changed, as: RecipeRuntimePlan.self); try value.validate(recipe: recipe, catalogRevision: recipe.source.registryRevision, assessmentTaskID: plan.assessmentTaskId, now: now) }
        var caps: [String: Any] = ["protocol_version": 1, "server_version": "0.15", "identity": task.actor, "role": "admin", "author_modes": false, "execute_modes": false, "inspect": true, "author_recipes": false, "runtime_verifications": true, "verify_recipe_runtime": true, "runtime_plan_versions": [1, 2]]
        let allowed: ControllerCapabilities = try decode(caps, as: ControllerCapabilities.self)
        expect(operation.permitsSubmit(allowed), "运行时提交不依赖模式执行或配方编辑权限")
        caps["runtime_plan_versions"] = [name == "uni" ? 1 : 2]
        let narrowed: ControllerCapabilities = try decode(caps, as: ControllerCapabilities.self)
        expect(!operation.permitsSubmit(narrowed), "服务收缩计划版本后禁止重发原规则")
        caps["runtime_plan_versions"] = [1, 2]
        caps["verify_recipe_runtime"] = false
        let closed: ControllerCapabilities = try decode(caps, as: ControllerCapabilities.self)
        expect(!operation.permitsSubmit(closed) && operation.permitsWithdrawal(closed), "运行时关闭禁止新发但保留原提交撤销")
        caps["identity"] = "changed"
        let stranger: ControllerCapabilities = try decode(caps, as: ControllerCapabilities.self)
        expect(!operation.permitsWithdrawal(stranger), "运行时撤销仍绑定原认证身份")
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        defer { try? FileManager.default.removeItem(at: directory) }
        try SubmissionJournal(directory: directory).saveOperation(operation)
        let reopened = try SubmissionJournal(directory: directory).loadPending(expected: .operation(operation))
        expect(reopened.key == operation.key && reopened.payload == operation.payload, "运行时journal重开保留原编号和全部参数")
        var values = fixture["checkpoints"] as! [String: Any]
        var badReport = values["runtime-result"] as! [String: Any]; badReport["deployable"] = true; values["runtime-result"] = badReport
        rejects("原生拒绝夸大部署资格的运行时回执") { let value: RecipeRuntimeTaskResult = try decode(values, as: RecipeRuntimeTaskResult.self); _ = try value.validatedResult(for: task) }
        values = fixture["checkpoints"] as! [String: Any]
        values.removeValue(forKey: "runtime-intent:n1")
        rejects("节点报告缺少原动作意图时不能显示成功") { let value: RecipeRuntimeTaskResult = try decode(values, as: RecipeRuntimeTaskResult.self); _ = try value.validatedResult(for: task) }
        values = fixture["checkpoints"] as! [String: Any]
        badReport = values["runtime-result"] as! [String: Any]
        var nodes = badReport["nodes"] as! [String: [String: Any]]
        var raw = nodes["n1"]!["value"] as! [String: Any]; raw["cleanup_confirmed"] = false
        nodes["n1"]!["value"] = raw; badReport["nodes"] = nodes; values["runtime-result"] = badReport
        rejects("清理未确认不能当成完成报告") { let value: RecipeRuntimeTaskResult = try decode(values, as: RecipeRuntimeTaskResult.self); _ = try value.validatedResult(for: task) }
        expect(task.displayName == "验证运行时依赖", "运行时任务有明确名称")
    }
}
