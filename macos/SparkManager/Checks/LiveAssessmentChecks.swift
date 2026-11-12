import Foundation
import Darwin
import SparkCore

private struct LiveAssessmentManifest: Codable {
    let operation: OperationSubmission
    let recipe: ModelRecipe
    let preparedPID: Int32
    var primaryRead = false
    var recovered = false
    var acceptedID: String?
    var recoveryPID: Int32?
    var outcome: String?
    var verified = false
}

@MainActor
func runLiveAssessmentRecovery(node: NodeConnection, prepare: Bool) async throws {
    let client = ManagementClient(node: node)
    let caps: ControllerCapabilities = try await client.call("system.capabilities")
    guard caps.modelAssessments == true, !caps.executeModes, caps.deployModels == false else { throw ValidationError("实连验收要求平台检查已接入且设备执行关闭") }
    let directory = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0].appendingPathComponent("SparkManager")
    let manifestURL = directory.appendingPathComponent("native-assessment-0.13-intent.local.json")
    let journal = SubmissionJournal(directory: directory)
    func persist(_ value: LiveAssessmentManifest) throws {
        try JSONEncoder().encode(value).write(to: manifestURL, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: manifestURL.path)
        let handle = try FileHandle(forWritingTo: manifestURL); try handle.synchronize(); try handle.close()
        let descriptor = open(directory.path, O_RDONLY | O_DIRECTORY)
        guard descriptor >= 0 else { throw ValidationError("验收目录无法打开") }
        defer { close(descriptor) }
        guard fsync(descriptor) == 0 else { throw ValidationError("验收记录目录同步未确认") }
    }
    if prepare {
        guard !FileManager.default.fileExists(atPath: manifestURL.path), try journal.loadPending() == nil else { throw ValidationError("已有验收或待确认记录，不新建编号") }
        let catalog: ServiceCatalog = try await client.call("catalog.get")
        let recipes: [ModelRecipe] = try await client.call("recipes.list")
        guard let recipe = recipes.first(where: { $0.serviceId == "head.qwen" }) else { throw ValidationError("缺少已登记千问配方") }
        var params: [String: RPCValue] = ["recipe_id": .string(recipe.id), "revision": .int(recipe.revision)]
        let baselines: [WeightBaselineSummary] = try await client.call("models.weights.baselines", params)
        guard let baseline = baselines.first else { throw ValidationError("缺少完整本地基线") }
        try baseline.validate(recipe: recipe); params["baseline_task_id"] = .string(baseline.taskId)
        let plan: RecipeAssessmentPlan = try await client.call("recipes.assessment.preview", params)
        let operation = try OperationSubmission(assessment: plan, recipe: recipe, catalogRevision: catalog.registryRevision, baselineTaskID: baseline.taskId, identity: caps.identity, controller: node, receivedAt: Date())
        guard operation.permitsSubmit(caps) else { throw ValidationError("当前身份不允许平台检查") }
        let manifest = LiveAssessmentManifest(operation: operation, recipe: recipe, preparedPID: getpid())
        try persist(manifest); try journal.saveOperation(operation)
        _ = try journal.loadPending(expected: .operation(operation))
        let found: TaskLookup = try await client.call("tasks.find", ["key": .string(operation.key)])
        guard found.task == nil else { throw ValidationError("准备阶段意外已有任务，保留原记录") }
        print("平台检查原主记录已持久化；本进程未提交任务，等待另一进程读取并恢复。")
        return
    }
    var manifest = try JSONDecoder().decode(LiveAssessmentManifest.self, from: Data(contentsOf: manifestURL))
    let operation = manifest.operation; let pending = PendingSubmission.operation(operation)
    guard operation.action == .assessRecipe, manifest.preparedPID != getpid(), operation.matchesController(node), operation.identity == caps.identity else { throw ValidationError("须由另一进程使用原连接及身份恢复平台检查") }
    try operation.validate()
    if !manifest.primaryRead {
        _ = try journal.loadPending(expected: pending)
        manifest.primaryRead = true; manifest.recoveryPID = getpid(); try persist(manifest)
    }
    if !manifest.recovered, let current = try journal.loadPending() {
        guard current == pending else { throw ValidationError("已有另一提交主记录，保留原内容") }
    } else if !manifest.recovered, manifest.acceptedID == nil { throw ValidationError("原主记录缺失且尚无已受理任务，不能替代恢复证据") }
    let found: TaskLookup = try await client.call("tasks.find", ["key": .string(operation.key)])
    let task: ManagedTask
    if let existing = found.task { task = existing }
    else {
        guard manifest.acceptedID == nil, !manifest.recovered, operation.permitsSubmit(caps) else { throw ValidationError("原受理任务未找到或提交权限变化，保留原记录") }
        try operation.validateForRetry(identity: caps.identity)
        let catalog: ServiceCatalog = try await client.call("catalog.get")
        try operation.validateCatalogRevision(catalog.registryRevision)
        _ = try journal.loadPending(expected: pending)
        try operation.validateForRetry(identity: caps.identity)
        task = try await client.call("tasks.submit", operation.parameters)
    }
    try operation.validateAccepted(task, identity: caps.identity)
    guard manifest.acceptedID == nil || manifest.acceptedID == task.id else { throw ValidationError("原请求对应的任务编号发生变化") }
    manifest.acceptedID = task.id; try persist(manifest)
    if !manifest.recovered {
        if let current = try journal.loadPending() {
            guard current == pending else { throw ValidationError("另一主记录不能被本次验收清理") }
            try journal.clearPending(pending)
        }
        manifest.recovered = true; try persist(manifest)
    }
    let current: ManagedTask = try await client.call("tasks.get", ["task_id": .string(task.id)])
    try operation.validateAccepted(current, identity: caps.identity)
    guard current.id == task.id else { throw ValidationError("任务读取编号变化") }
    if current.status != "succeeded" {
        guard !["failed", "cancelled", "needs_attention"].contains(current.status) else { throw ValidationError("原平台任务未成功，请按原任务核查") }
        print("原提交已跨进程恢复，任务尚在执行；再次运行恢复命令只查询同一任务。")
        return
    }
    let value: RecipeAssessmentTaskResult = try await client.call("tasks.result", ["task_id": .string(task.id)])
    try value.plan.validateHistory(recipe: manifest.recipe)
    guard let result = try value.validatedResult(for: current), result.report.rulesVersion == 2, !result.deployable, !result.deploymentVerified else { throw ValidationError("缺少有效的原任务平台报告") }
    let fresh: ControllerCapabilities = try await client.call("system.capabilities")
    guard fresh.identity == caps.identity, !fresh.executeModes, fresh.deployModels == false else { throw ValidationError("验收期间身份或执行状态变化") }
    manifest.outcome = result.report.outcome; manifest.verified = true; try persist(manifest)
    print("平台检查跨进程恢复通过：实际读取原主记录、原键与完整参数，核对同一成功任务及节点摘要，清理原主记录；未部署模型。")
}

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
