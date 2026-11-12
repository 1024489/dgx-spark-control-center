import Foundation
import CryptoKit
import SparkCore

func checkAssessmentContracts() throws {
    func decode<T: Decodable>(_ value: [String: Any], as type: T.Type) throws -> T {
        try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "a", "ok": true, "result": value]), requestID: "a")
    }
    let digest = String(repeating: "a", count: 64)
    let image = "sha256:" + String(repeating: "d", count: 64)
    let config = String(repeating: "e", count: 64), modelConfig = String(repeating: "f", count: 64)
    let modelIdentity = ["device": 1, "inode": 2, "size": 100, "mtime_ns": 3]
    let identity = modelIdentity.merging(["ctime_ns": 4]) { _, new in new }
    let expected: [String: Any] = ["container_id": String(repeating: "c", count: 64), "image_id": image, "container_config_sha256": config, "model_config_sha256": modelConfig, "model_config_file_identity": modelIdentity]
    let sourceMember: [String: Any] = ["binding": "qwen", "container": "registered-model", "container_id": expected["container_id"]!, "image_id": image, "container_config_sha256": config, "parameters": ["model": "/models/actual"], "model": ["config_sha256": modelConfig, "file_identity": modelIdentity]]
    let source: [String: Any] = ["registry_revision": 4, "service_id": "chat", "fingerprint": digest, "protected": false, "members": ["head": sourceMember], "observations": ["head": 100], "weights_verified": false, "deployable": false]
    let recipeDocument: [String: Any] = ["id": "recipe-one", "revision": 2, "name": "原生检查配方", "description": "", "service_id": "chat", "source_id": "source-one", "source_revision": 1, "source": source, "source_confirmed_at": 100, "protected": false, "status": "draft", "weights_verified": false, "deployable": false, "parameters": ["head": ["model": "/models/actual", "max_model_len": 32768]], "overrides": [:]]
    let recipe: ModelRecipe = try decode(recipeDocument, as: ModelRecipe.self)
    let file: [String: Any] = ["name": "model.safetensors", "size": 100, "identity": identity]
    let manifest: [String: Any] = ["version": 1, "format": "safetensors_single", "source": expected, "index": NSNull(), "files": [file], "total_bytes": 100, "weights_verified": false, "trusted_source": false, "manifest_sha256": digest]
    let member: [String: Any] = ["binding": "qwen", "expected": expected, "manifest": manifest, "transport_pin": digest]
    let filePlan: [String: Any] = ["version": 1, "recipe_id": recipe.id, "revision": recipe.revision, "source_id": recipe.sourceId, "source_revision": recipe.sourceRevision, "service_id": recipe.serviceId, "source_fingerprint": digest, "catalog_revision": 4, "mode": "compare", "baseline_task_id": "baseline-one", "nodes": ["head": member], "total_bytes": 100, "trusted_source": false, "plan_sha256": digest]
    let planDocument: [String: Any] = ["version": 1, "rules_version": 2, "recipe_id": recipe.id, "revision": recipe.revision, "recipe_sha256": digest, "baseline_task_id": "baseline-one", "baseline_sha256": digest, "file_plan": filePlan, "plan_sha256": digest]
    let plan: RecipeAssessmentPlan = try decode(planDocument, as: RecipeAssessmentPlan.self)
    try plan.validate(recipe: recipe, catalogRevision: 4, baselineTaskID: "baseline-one")
    expect(plan.filePlan.nodes.count == 1 && recipe.source.members["head"]?.model != nil, "平台计划保留配置文件身份与精确基线")
    for changes in [["revision": 3], ["baseline_task_id": "other"], ["rules_version": 99], ["recipe_sha256": "bad"]] as [[String: Any]] {
        var value = planDocument; value.merge(changes) { _, new in new }
        rejects("平台计划不能改绑修订、基线或未知规则") { let changed: RecipeAssessmentPlan = try decode(value, as: RecipeAssessmentPlan.self); try changed.validate(recipe: recipe, catalogRevision: 4, baselineTaskID: "baseline-one") }
    }
    rejects("目录变化后平台预览不可提交") { try plan.validate(recipe: recipe, catalogRevision: 5, baselineTaskID: "baseline-one") }
    var wrongExpected = expected; wrongExpected["model_config_sha256"] = String(repeating: "b", count: 64)
    var wrongManifest = manifest; wrongManifest["source"] = wrongExpected
    var wrongMember = member; wrongMember["expected"] = wrongExpected; wrongMember["manifest"] = wrongManifest
    var wrongFilePlan = filePlan; wrongFilePlan["nodes"] = ["head": wrongMember]
    var wrongPlan = planDocument; wrongPlan["file_plan"] = wrongFilePlan
    rejects("平台计划必须校对模型配置摘要，不能只核对容器") { let value: RecipeAssessmentPlan = try decode(wrongPlan, as: RecipeAssessmentPlan.self); try value.validate(recipe: recipe, catalogRevision: 4, baselineTaskID: "baseline-one") }
    let now = Date(timeIntervalSince1970: 100)
    let operation = try OperationSubmission(assessment: plan, recipe: recipe, catalogRevision: 4, baselineTaskID: "baseline-one", identity: "uid:501", controller: node(), receivedAt: now, now: now)
    expect(operation.action == .assessRecipe && operation.payload["baseline_task_id"] == .string("baseline-one"), "平台检查使用统一提交并固定完整基线")
    rejects("未经预览不能直接构造平台检查") { _ = try OperationSubmission(action: .assessRecipe, payload: operation.payload, identity: "uid:501", controller: node()) }
    rejects("过期平台确认不可提交") { _ = try OperationSubmission(assessment: plan, recipe: recipe, catalogRevision: 4, baselineTaskID: "baseline-one", identity: "uid:501", controller: node(), receivedAt: now, now: Date(timeIntervalSince1970: 221)) }
    rejects("平台提交重试不能跟随新目录") { try operation.validateCatalogRevision(5) }
    let capability: [String: Any] = ["protocol_version": 1, "server_version": "0.13.1", "identity": "uid:501", "role": "admin", "author_modes": false, "execute_modes": false, "inspect": true, "author_recipes": false, "model_assessments": true, "assess_recipes": true]
    let caps: ControllerCapabilities = try decode(capability, as: ControllerCapabilities.self)
    expect(operation.permitsSubmit(caps) && operation.permitsWithdrawal(caps), "平台检查有独立权限，不借用配方编辑权限")
    for changes in [["assess_recipes": false], ["role": "viewer"], ["identity": "uid:502"]] as [[String: Any]] {
        var value = capability; value.merge(changes) { _, new in new }
        let limited: ControllerCapabilities = try decode(value, as: ControllerCapabilities.self)
        expect(!operation.permitsSubmit(limited) && !operation.permitsWithdrawal(limited), "平台检查权限或身份变化后禁止发送及撤销")
    }
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("spark-assessment-" + UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: directory) }
    let journal = SubmissionJournal(directory: directory); try journal.saveOperation(operation)
    let restored = try journal.loadPending(expected: .operation(operation))
    expect(restored == .operation(operation), "平台检查从同一主记录恢复原身份及完整请求")
    var taskDocument: [String: Any] = ["id": "assessment-task", "actor": "uid:501", "idem_key": operation.key, "action": "assess_recipe", "status": "running", "created_at": 100, "payload": try JSONSerialization.jsonObject(with: JSONEncoder().encode(operation.payload))]
    let task: ManagedTask = try decode(taskDocument, as: ManagedTask.self)
    expect(task.displayName == "检查配方平台" && task.canRequestCancel, "平台检查任务有明确名称及运行中边界取消")
    try operation.validateAccepted(task, identity: "uid:501")
    let components: [String: Any] = ["vllm": ["status": "read", "path": "/opt/venv/vllm/_version.py", "sha256": digest, "version": "0.31.0"], "torch": ["status": "read", "path": "/opt/venv/torch/version.py", "sha256": digest, "version": "2.13.0", "cuda": "13.0"], "transformers": ["status": "read", "path": "/opt/venv/transformers/__init__.py", "sha256": digest], "ray": ["status": "unavailable", "reason": "fixed_runtime_file_not_found"]]
    let runtime: [String: Any] = ["version": 1, "origin": "registered_container_literal_files", "source": expected, "host": ["system": "Linux", "architecture": "aarch64", "kernel": "6.11.0", "boot_id": "11111111-2222-3333-4444-555555555555", "gpus": [["name": "NVIDIA GB10", "driver_version": "580.95.05", "compute_capability": "12.1"]]], "image": ["id": image, "architecture": "arm64", "os": "linux", "repo_digests": []], "model": ["config_sha256": modelConfig, "model_type": "qwen3_5", "architectures": [], "dtype": "bfloat16", "max_position_embeddings": 65536], "components": components, "complete": false, "deployment_verified": false]
    let runtimeHash = SHA256.hash(data: try JSONSerialization.data(withJSONObject: runtime, options: [.sortedKeys, .withoutEscapingSlashes])).map { String(format: "%02x", $0) }.joined()
    var checks = ["host_platform", "image_platform", "gpu_target", "cuda_driver", "package_declarations", "declared_context"].map { ["id": $0, "node": "head", "status": $0 == "package_declarations" ? "unknown" : "passed", "title": "平台声明", "detail": "尚需实际验证"] as [String: Any] }
    checks.append(["id": "isolated_validation", "node": NSNull(), "status": "unknown", "title": "隔离验证", "detail": "尚未执行"])
    let report: [String: Any] = ["rules_version": 2, "outcome": "requires_validation", "deployable": false, "deployment_verified": false, "checks": checks, "references": []]
    let resultDocument: [String: Any] = ["version": 1, "recipe_id": recipe.id, "revision": recipe.revision, "plan_sha256": digest, "recipe_sha256": digest, "baseline_task_id": "baseline-one", "baseline_sha256": digest, "checked_at": 100, "expires_at": 700, "runtimes": ["head": runtime], "report": report, "deployable": false, "deployment_verified": false]
    let confirmation: [String: Any] = ["sha256": runtimeHash, "checked_at": 100]
    let checkpointDocument: [String: Any] = ["assessment-plan": planDocument, "assessment-result": resultDocument, "assessment-confirmed:head": confirmation]
    let underscoreJSON = String(decoding: try JSONSerialization.data(withJSONObject: checkpointDocument), as: UTF8.self).replacingOccurrences(of: "head", with: "head_node")
    let underscoreDocument = try JSONSerialization.jsonObject(with: Data(underscoreJSON.utf8)) as! [String: Any]
    let underscoreResult: RecipeAssessmentTaskResult = try decode(underscoreDocument, as: RecipeAssessmentTaskResult.self)
    expect(Set(underscoreResult.confirmations.keys) == ["head_node"], "节点确认字典保留原下划线ID")
    let underscoreValidated = try underscoreResult.validatedResult(for: task)
    expect(underscoreValidated?.runtimes["head_node"] != nil, "含下划线的节点确认键不被蛇形字段转换改名")
    let result: RecipeAssessmentTaskResult = try decode(checkpointDocument, as: RecipeAssessmentTaskResult.self)
    let validated = try result.validatedResult(for: task)
    expect(validated?.report.outcome == "requires_validation" && validated?.isExpired(now: Date(timeIntervalSince1970: 701)) == true, "平台结果按原任务核对并保留证据过期状态")
    for changes in [["deployable": true], ["revision": 3], ["expires_at": 701]] as [[String: Any]] {
        var changedResult = resultDocument; changedResult.merge(changes) { _, new in new }
        var changed = checkpointDocument; changed["assessment-result"] = changedResult
        rejects("平台结果不能改绑或提高部署资格") { let value: RecipeAssessmentTaskResult = try decode(changed, as: RecipeAssessmentTaskResult.self); _ = try value.validatedResult(for: task) }
    }
    var changedRuntime = runtime; changedRuntime["complete"] = true
    var changedResult = resultDocument; changedResult["runtimes"] = ["head": changedRuntime]
    var changed = checkpointDocument; changed["assessment-result"] = changedResult
    rejects("最终确认指纹不同不能显示有效平台结果") { let value: RecipeAssessmentTaskResult = try decode(changed, as: RecipeAssessmentTaskResult.self); _ = try value.validatedResult(for: task) }
    taskDocument["payload"] = ["recipe_id": recipe.id, "revision": recipe.revision, "baseline_task_id": "different", "plan_sha256": digest]
    let otherTask: ManagedTask = try decode(taskDocument, as: ManagedTask.self)
    rejects("其他基线任务不能复用平台结果") { _ = try result.validatedResult(for: otherTask) }
    var missing = checkpointDocument; missing.removeValue(forKey: "assessment-confirmed:head")
    rejects("缺少节点最终确认不能显示完整报告") { let value: RecipeAssessmentTaskResult = try decode(missing, as: RecipeAssessmentTaskResult.self); _ = try value.validatedResult(for: task) }
    let summary: [String: Any] = ["task_id": "assessment-task", "recipe_id": recipe.id, "revision": recipe.revision, "baseline_task_id": "baseline-one", "status": "succeeded", "created_at": 100, "outcome": "requires_validation", "checked_at": 100, "expires_at": 700, "expired": false]
    let item: RecipeAssessmentSummary = try decode(summary, as: RecipeAssessmentSummary.self)
    try item.validate(recipe: recipe)
    expect(item.taskId == task.id, "平台检查历史固定原配方修订和任务身份")
    for changes in [["recipe_id": "different"], ["checked_at": NSNull()], ["outcome": "deployable"]] as [[String: Any]] {
        var changed = summary; changed.merge(changes) { _, new in new }
        rejects("平台历史记录缺失或错绑时不显示成功") { let value: RecipeAssessmentSummary = try decode(changed, as: RecipeAssessmentSummary.self); try value.validate(recipe: recipe) }
    }
}
