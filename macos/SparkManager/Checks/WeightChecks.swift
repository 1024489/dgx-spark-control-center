import Foundation
import SparkCore

func checkWeightContracts(recipe: ModelRecipe) throws {
    func decode<T: Decodable>(_ value: [String: Any], as type: T.Type) throws -> T {
        try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "w", "ok": true, "result": value]), requestID: "w")
    }
    let fingerprint = String(repeating: "a", count: 64)
    let identity = ["device": 1, "inode": 2, "size": 100, "mtime_ns": 3, "ctime_ns": 4]
    let file: [String: Any] = ["name": "model.safetensors", "size": 100, "identity": identity]
    let source: [String: Any] = ["container_id": String(repeating: "c", count: 64), "image_id": "sha256:" + String(repeating: "d", count: 64), "container_config_sha256": String(repeating: "e", count: 64)]
    let manifest: [String: Any] = ["version": 1, "format": "safetensors_single", "source": source, "index": NSNull(), "files": [file], "total_bytes": 100, "weights_verified": false, "trusted_source": false, "manifest_sha256": fingerprint]
    let member: [String: Any] = ["binding": "qwen", "expected": source, "manifest": manifest, "transport_pin": fingerprint]
    let document: [String: Any] = ["version": 1, "recipe_id": recipe.id, "revision": recipe.revision, "source_id": recipe.sourceId, "source_revision": recipe.sourceRevision, "service_id": recipe.serviceId, "source_fingerprint": recipe.source.fingerprint, "catalog_revision": 4, "mode": "capture", "baseline_task_id": NSNull(), "nodes": ["head": member], "total_bytes": 100, "trusted_source": false, "plan_sha256": fingerprint]
    let plan: WeightCheckPlan = try decode(document, as: WeightCheckPlan.self)
    try plan.validate(recipe: recipe, catalogRevision: 4, baselineTaskID: nil)
    expect(plan.fileCount == 1 && plan.totalBytes == 100, "校验预览保留完整文件及实际字节数")
    rejects("目录变化后原校验预览不可提交") { try plan.validate(recipe: recipe, catalogRevision: 5, baselineTaskID: nil) }
    for change in [["total_bytes": 99], ["trusted_source": true], ["recipe_id": "another"], ["source_revision": 99], ["nodes": [:]], ["mode": "compare"]] as [[String: Any]] {
        var changed = document; changed.merge(change) { _, new in new }
        rejects("校验预览缺失或来源声明不符") {
            let value: WeightCheckPlan = try decode(changed, as: WeightCheckPlan.self)
            try value.validate(recipe: recipe, catalogRevision: 4, baselineTaskID: nil)
        }
    }
    let now = Date(timeIntervalSince1970: 100)
    let operation = try OperationSubmission(weights: plan, recipe: recipe, catalogRevision: 4, baselineTaskID: nil, identity: "uid:501", controller: node(), receivedAt: now, now: now)
    expect(operation.action == .verifyModelFiles && operation.payload["plan_sha256"] == .string(fingerprint), "文件校验固定原预览指纹并复用统一提交")
    try operation.validateCatalogRevision(4)
    rejects("重试校验时目录变化必须保留原记录并拒绝重发") { try operation.validateCatalogRevision(5) }
    rejects("未核对预览不能直接构造文件校验提交") { _ = try OperationSubmission(action: .verifyModelFiles, payload: operation.payload, identity: "uid:501", controller: node()) }
    rejects("校验确认过期必须重新预览") { _ = try OperationSubmission(weights: plan, recipe: recipe, catalogRevision: 4, baselineTaskID: nil, identity: "uid:501", controller: node(), receivedAt: now, now: Date(timeIntervalSince1970: 221)) }
    let capability: [String: Any] = ["protocol_version": 1, "server_version": "0.11.0", "identity": "uid:501", "role": "admin", "author_modes": false, "execute_modes": false, "inspect": true, "author_recipes": false, "verify_model_files": true]
    let caps: ControllerCapabilities = try decode(capability, as: ControllerCapabilities.self)
    expect(operation.permitsSubmit(caps) && operation.permitsWithdrawal(caps), "文件校验使用独立能力，部署和模式关闭仍可校验")
    var disabled = capability; disabled["verify_model_files"] = false
    let disabledCaps: ControllerCapabilities = try decode(disabled, as: ControllerCapabilities.self)
    expect(!operation.permitsSubmit(disabledCaps) && !operation.permitsWithdrawal(disabledCaps), "未获校验能力不能发送或撤销")
    var summary: [String: Any] = ["task_id": "baseline-one", "source_id": recipe.sourceId, "source_revision": recipe.sourceRevision, "source_fingerprint": recipe.source.fingerprint, "mode": "capture", "total_bytes": 100, "completed_at": 100, "complete": true, "trusted_source": false, "matches_baseline": NSNull()]
    let baseline: WeightBaselineSummary = try decode(summary, as: WeightBaselineSummary.self)
    try baseline.validate(recipe: recipe)
    summary["complete"] = false
    rejects("不完整记录不能用作基线") { let value: WeightBaselineSummary = try decode(summary, as: WeightBaselineSummary.self); try value.validate(recipe: recipe) }
    let hash: [String: Any] = ["manifest_sha256": fingerprint, "file_index": 0, "file": file, "sha256": String(repeating: "b", count: 64), "bytes_hashed": 100, "trusted_source": false, "cache_advice_used": false]
    let resultDocument: [String: Any] = ["version": 1, "plan_sha256": fingerprint, "recipe_id": recipe.id, "revision": recipe.revision, "source_id": recipe.sourceId, "source_revision": recipe.sourceRevision, "source_fingerprint": recipe.source.fingerprint, "mode": "capture", "baseline_task_id": NSNull(), "total_bytes": 100, "complete": true, "trusted_source": false, "matches_baseline": NSNull(), "nodes": ["head": [hash]], "indexes": ["head": NSNull()], "completed_at": 100]
    let result: WeightCheckResult = try decode(resultDocument, as: WeightCheckResult.self)
    try result.validate(plan: plan)
    expect(result.fileCount == 1 && result.matchesBaseline == nil, "完整首次基线仍不宣称已对比或官方认证")
    var partial = resultDocument; partial["nodes"] = ["head": []]
    rejects("部分文件回执不能显示完整校验结果") { let value: WeightCheckResult = try decode(partial, as: WeightCheckResult.self); try value.validate(plan: plan) }
    let data = try JSONEncoder().encode(operation)
    let restored = try JSONDecoder().decode(OperationSubmission.self, from: data)
    expect(restored == operation && restored.catalogRevision == 4, "校验重启恢复保留目录修订与同一请求编号")
    let taskDocument: [String: Any] = ["id": "weight-task", "actor": "uid:501", "idem_key": operation.key, "action": "verify_model_files", "status": "running", "created_at": 100, "payload": try JSONSerialization.jsonObject(with: JSONEncoder().encode(operation.payload))]
    let task: ManagedTask = try decode(taskDocument, as: ManagedTask.self)
    expect(task.displayName == "校验模型文件" && task.canRequestCancel, "运行中的文件校验可在任务中心请求边界取消")
    let checkpoints: WeightTaskResult = try decode(["weight-plan": document, "weight-result": resultDocument], as: WeightTaskResult.self)
    let verified = try checkpoints.validatedResult(for: task)
    expect(verified?.fileCount == 1, "原任务的连字符回执字段按真实协议读取")
    var otherTaskDocument = taskDocument; otherTaskDocument["payload"] = ["recipe_id": "other", "revision": 2, "plan_sha256": fingerprint]
    let otherTask: ManagedTask = try decode(otherTaskDocument, as: ManagedTask.self)
    rejects("其他任务的结果不能显示为原文件校验成功") { _ = try checkpoints.validatedResult(for: otherTask) }
    var emptyPlan = document; emptyPlan["nodes"] = [:]; emptyPlan["total_bytes"] = 0
    var emptyResult = resultDocument; emptyResult["nodes"] = [:]; emptyResult["indexes"] = [:]; emptyResult["total_bytes"] = 0
    rejects("空计划和空成功回执不能显示为完整基线") {
        let value: WeightTaskResult = try decode(["weight-plan": emptyPlan, "weight-result": emptyResult], as: WeightTaskResult.self)
        _ = try value.validatedResult(for: task)
    }
    var negativeFile = file; negativeFile["size"] = -100; negativeFile["identity"] = ["device": 1, "inode": 2, "size": -100, "mtime_ns": 3, "ctime_ns": 4]
    var negativeManifest = manifest; negativeManifest["files"] = [negativeFile]; negativeManifest["total_bytes"] = -100
    var negativeMember = member; negativeMember["manifest"] = negativeManifest
    var negativePlan = document; negativePlan["nodes"] = ["head": negativeMember]; negativePlan["total_bytes"] = -100
    var negativeHash = hash; negativeHash["file"] = negativeFile; negativeHash["bytes_hashed"] = -100
    var negativeResult = resultDocument; negativeResult["nodes"] = ["head": [negativeHash]]; negativeResult["total_bytes"] = -100
    rejects("负文件大小的成对计划与回执不能显示完整成功") {
        let value: WeightTaskResult = try decode(["weight-plan": negativePlan, "weight-result": negativeResult], as: WeightTaskResult.self)
        _ = try value.validatedResult(for: task)
    }
}
