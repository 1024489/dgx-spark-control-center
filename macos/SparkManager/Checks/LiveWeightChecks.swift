import Foundation
import Darwin
import SparkCore

private struct LiveWeightManifest: Codable {
    let operation: OperationSubmission
    var acceptedID: String?
    var verified: Bool?
    var recovered = false
    var cancelled = false
}

@MainActor
func runLiveWeightChecks(node: NodeConnection, phase: String) async throws {
    let client = ManagementClient(node: node)
    let caps: ControllerCapabilities = try await client.call("system.capabilities")
    guard caps.verifyModelFiles == true, caps.role == "admin", !caps.executeModes, caps.deployModels == false else { throw ValidationError("实连校验要求管理员文件能力和设备执行关闭") }
    let directory = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0].appendingPathComponent("SparkManager")
    let manifestURL = directory.appendingPathComponent("native-weight-0.11-intent.local.json")
    let receiptURL = directory.appendingPathComponent("native-weight-0.11-readback.local.json")
    let journal = SubmissionJournal(directory: directory)
    func persist<T: Encodable>(_ value: T, to url: URL) throws {
        try JSONEncoder().encode(value).write(to: url, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
        let file = try FileHandle(forWritingTo: url); try file.synchronize(); try file.close()
        let descriptor = open(directory.path, O_RDONLY | O_DIRECTORY)
        guard descriptor >= 0 else { throw ValidationError("验收目录未能打开同步") }
        defer { close(descriptor) }
        guard fsync(descriptor) == 0 else { throw ValidationError("验收记录目录未确认持久化") }
    }
    let catalog: ServiceCatalog = try await client.call("catalog.get")
    let recipes: [ModelRecipe] = try await client.call("recipes.list")
    if phase == "read" {
        var records: [String: [String: RPCValue]] = [:]
        for recipe in recipes {
            let refs: [String: RPCValue] = ["recipe_id": .string(recipe.id), "revision": .int(recipe.revision)]
            let summaries: [WeightBaselineSummary] = try await client.call("models.weights.baselines", refs)
            for summary in summaries { try summary.validate(recipe: recipe) }
            let plan: WeightCheckPlan = try await client.call("models.weights.preview", refs)
            try plan.validate(recipe: recipe, catalogRevision: catalog.registryRevision, baselineTaskID: nil)
            var completed = 0
            for summary in summaries {
                let task: ManagedTask = try await client.call("tasks.get", ["task_id": .string(summary.taskId)])
                let value: WeightTaskResult = try await client.call("tasks.result", ["task_id": .string(summary.taskId)])
                guard task.status == "succeeded", let result = try value.validatedResult(for: task), result.complete else { throw ValidationError("完整基线缺少原任务及完整回执") }
                completed += 1
            }
            records[recipe.id] = ["service_id": .string(recipe.serviceId), "nodes": .int(plan.nodes.count), "files": .int(plan.fileCount), "total_bytes": .int(plan.totalBytes), "complete_baselines": .int(completed), "deployable": .bool(recipe.deployable)]
        }
        guard records.count >= 3, records.values.contains(where: { $0["files"] == .int(96) }), records.values.contains(where: { $0["complete_baselines"] == .int(2) }) else { throw ValidationError("实际单机/双机文件及向量完整回执未齐备") }
        try persist(records, to: receiptURL)
        print("原生文件实连读取通过：\(records.count)项配方，包含双机96文件及向量两条完整基线；仅查询，不提交读取任务。")
        return
    }
    if phase == "submit" {
        guard !FileManager.default.fileExists(atPath: manifestURL.path), try journal.loadPending() == nil else { throw ValidationError("已有验收或待确认记录，不重新生成编号") }
        guard let recipe = recipes.first(where: { $0.serviceId == "worker.embedding" }) else { throw ValidationError("缺少已登记向量配方") }
        var params: [String: RPCValue] = ["recipe_id": .string(recipe.id), "revision": .int(recipe.revision)]
        let baselines: [WeightBaselineSummary] = try await client.call("models.weights.baselines", params)
        guard let baseline = baselines.first else { throw ValidationError("缺少已有完整本地基线") }
        try baseline.validate(recipe: recipe); params["baseline_task_id"] = .string(baseline.taskId)
        let plan: WeightCheckPlan = try await client.call("models.weights.preview", params)
        let operation = try OperationSubmission(weights: plan, recipe: recipe, catalogRevision: catalog.registryRevision, baselineTaskID: baseline.taskId, identity: caps.identity, controller: node, receivedAt: Date())
        var manifest = LiveWeightManifest(operation: operation)
        try persist(manifest, to: manifestURL); try journal.saveOperation(operation)
        let fresh: ControllerCapabilities = try await client.call("system.capabilities")
        guard operation.permitsSubmit(fresh), !fresh.executeModes, fresh.deployModels == false else { throw ValidationError("认证身份或设备控制状态变化") }
        try operation.validateForRetry(identity: fresh.identity)
        let found: TaskLookup = try await client.call("tasks.find", ["key": .string(operation.key)])
        let task: ManagedTask
        if let found = found.task { task = found }
        else { task = try await client.call("tasks.submit", operation.parameters) }
        try operation.validateAccepted(task, identity: fresh.identity)
        manifest.acceptedID = task.id; try persist(manifest, to: manifestURL)
        _ = try journal.loadPending(expected: .operation(operation))
        print("原生文件任务已受理，原始提交记录保留；请由另一进程恢复并取消本次测试请求。")
        return
    }
    var manifest = try JSONDecoder().decode(LiveWeightManifest.self, from: Data(contentsOf: manifestURL))
    guard manifest.operation.matchesController(node), manifest.operation.identity == caps.identity else { throw ValidationError("原连接或认证身份不符") }
    let pending = PendingSubmission.operation(manifest.operation)
    let verified = manifest.verified == true || manifest.recovered
    if !verified { _ = try journal.loadPending(expected: pending) }
    let found: TaskLookup = try await client.call("tasks.find", ["key": .string(manifest.operation.key)])
    guard let task = found.task, task.id == manifest.acceptedID else { throw ValidationError("缺少原任务；保留原提交记录") }
    try manifest.operation.validateAccepted(task, identity: caps.identity)
    if !verified {
        manifest.verified = true; try persist(manifest, to: manifestURL)
    }
    if !manifest.recovered {
        if let current = try journal.loadPending() {
            guard current == pending else { throw ValidationError("已有其他待确认操作，不清理其主记录") }
            try journal.clearPending(pending)
        }
        manifest.recovered = true; try persist(manifest, to: manifestURL)
    }
    if task.status != "cancelled" {
        guard task.canRequestCancel else { throw ValidationError("原任务已进入不能取消的状态，请按原任务记录核对") }
        let response: ManagedTask = try await client.call("tasks.cancel", ["task_id": .string(task.id)])
        try manifest.operation.validateAccepted(response, identity: caps.identity)
        if response.status != "cancelled" {
            print("原请求已经恢复，取消请求已受理但未结束；可用同一恢复命令继续查询原任务。")
            return
        }
    }
    manifest.cancelled = true; try persist(manifest, to: manifestURL)
    print("原生文件任务跨进程恢复通过：原主记录已读取、同编号同任务已核对、主记录已清理、取消已确认；未新增基线。")
}
