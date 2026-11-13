import Foundation
import SparkCore

private func dlObject(_ value: RPCValue?) throws -> [String: RPCValue] {
    guard case let .object(v) = value else { throw ValidationError("下载夹具对象缺失") }; return v
}
private func downloadTask(_ raw: [String: RPCValue]) throws -> ManagedTask {
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    return try decoder.decode(ManagedTask.self, from: JSONEncoder().encode(raw))
}
func downloadCaps(_ role: String = "admin", enabled: Bool = true, tasks: Bool = true) throws -> ControllerCapabilities {
    try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "d", "ok": true, "result": ["protocol_version": 1, "server_version": "0.27.0", "identity": "uid:501", "role": role, "author_modes": false, "execute_modes": false, "inspect": true, "download_tasks": tasks, "download_models": enabled, "download_resume": enabled, "download_task_actions": ["download_model", "pause_download", "resume_download"]]]), requestID: "d")
}
func downloadChecks() throws {
    let fixture = try JSONDecoder().decode([String: RPCValue].self, from: Data(downloadFixtureJSON.utf8))
    let catalog = try ModelDownloadCatalog(raw: dlObject(fixture["catalog"])), raw = try dlObject(fixture["plan"])
    let plan = try ModelDownloadPlan(raw: raw), integral = try ModelDownloadPlan(raw: dlObject(fixture["integral_plan"]))
    expect(catalog.nodeID == "worker" && catalog.roots.count == 1 && catalog.canDownload, "下载根和来源来自原目录")
    var emptyResponse = try dlObject(fixture["catalog"]), emptyCatalog = try dlObject(emptyResponse["catalog"])
    emptyCatalog["roots"] = .object([:]); emptyCatalog["allowed_hosts"] = .array([]); emptyCatalog["enabled"] = .bool(false); emptyResponse["catalog"] = .object(emptyCatalog); emptyResponse["can_download"] = .bool(false)
    let unconfigured = try ModelDownloadCatalog(raw: emptyResponse)
    expect(unconfigured.roots.isEmpty && unconfigured.allowedHosts.isEmpty && !unconfigured.canDownload, "合法关闭空目录显示尚未配置而非协议错误")
    expect(plan.manifest.files.count == 1 && plan.totalBytes == 8 && plan.manifest.sha256.count == 64, "Python完整清单和预览摘要在Swift核对")
    expect(integral.checkedAt == 1000, "整秒计划按Python浮点规范核对摘要")
    var bad = raw; bad["total_bytes"] = .int(9)
    rejects("下载总量不能换绑") { _ = try ModelDownloadPlan(raw: bad) }
    bad = raw; bad["actor"] = .string("uid:502")
    rejects("计划身份篡改摘要不能通过") { _ = try ModelDownloadPlan(raw: bad) }
    let received = Date(timeIntervalSince1970: 1000.125)
    let operation = try OperationSubmission(download: plan, identity: "uid:501", controller: node(), receivedAt: received, now: received)
    expect(operation.action == .downloadModel && operation.payload["manifest"] == .object(plan.manifest.raw), "完整清单进入统一原提交")
    rejects("泛型构造不能绕过下载预览") { _ = try OperationSubmission(action: .downloadModel, payload: operation.payload, identity: operation.identity, controller: node()) }
    rejects("下载确认不能借另一身份提交") { _ = try OperationSubmission(download: plan, identity: "uid:502", controller: node(), receivedAt: received, now: received) }
    rejects("读取耗时包含在下载确认期限中") { _ = try OperationSubmission(download: plan, identity: operation.identity, controller: node(), receivedAt: received, now: received.addingTimeInterval(121)) }
    try operation.validateDownloadPreview(plan)
    let adminCaps = try downloadCaps(), closedCaps = try downloadCaps(enabled: false)
    expect(operation.permitsSubmit(adminCaps) && operation.permitsWithdrawal(closedCaps), "关闭新执行仍可撤销原下载意图")
    for caps in [try downloadCaps("viewer"), try downloadCaps("operator"), try downloadCaps(tasks: false), try storageCaps()] {
        expect(!operation.permitsSubmit(caps) && !operation.permitsWithdrawal(caps), "旧组件或非管理员不开放下载")
    }
    expect(!operation.permitsSubmit(closedCaps), "独立下载开关关闭不允许新执行")
    let task = try downloadTask(dlObject(fixture["paused_task"])), resume = try ModelDownloadResumePlan(raw: dlObject(fixture["resume_plan"]))
    try task.validateDownloadReference(task)
    var advanced = try dlObject(fixture["paused_task"]); advanced["status"] = .string("running")
    try downloadTask(advanced).validateDownloadReference(task)
    expect(true, "原下载引用允许状态推进但保持原身份和完整参数")
    for (field, value) in [("id", RPCValue.string(String(repeating: "f", count: 32))), ("actor", .string("uid:502")), ("idem_key", .string("another-key")), ("action", .string("inspect"))] {
        var changed = try dlObject(fixture["paused_task"]); changed[field] = value
        rejects("下载引用不能替换原身份："+field) { try downloadTask(changed).validateDownloadReference(task) }
    }
    var substitutedManifest = try dlObject(task.payload["manifest"]); substitutedManifest["source_revision"] = .string(String(repeating: "b", count: 40))
    for (field, value) in [("node_id", RPCValue.string("head")), ("root_id", .string("another-root")), ("plan_sha256", .string(String(repeating: "f", count: 64))), ("manifest", .object(substitutedManifest))] {
        var changed = try dlObject(fixture["paused_task"]), payload = try dlObject(changed["payload"])
        payload[field] = value; changed["payload"] = .object(payload)
        rejects("同编号下载引用不能替换原完整参数："+field) { try downloadTask(changed).validateDownloadReference(task) }
    }
    let controlReference = try downloadTask(dlObject(fixture["resume_control"]))
    try controlReference.validateDownloadReference(controlReference)
    var changedControl = try dlObject(fixture["resume_control"]), controlPayload = try dlObject(changedControl["payload"])
    controlPayload["task_id"] = .string(String(repeating: "f", count: 32)); changedControl["payload"] = .object(controlPayload)
    rejects("下载控制引用不能替换原下载编号") { try downloadTask(changedControl).validateDownloadReference(controlReference) }
    let projection = try JSONDecoder().decode([String: RPCValue].self, from: Data(downloadReferenceFixtureJSON.utf8))
    let listedRaw = try dlObject(projection["listed"]), detailRaw = try dlObject(projection["detail"])
    let listed = try downloadTask(listedRaw), detail = try downloadTask(detailRaw)
    try detail.validateDownloadReference(listed)
    expect(true, "正式tasks.list清单摘要可绑定tasks.get完整下载")
    for (field, value) in [("node_id", RPCValue.string("head")), ("root_id", .string("another-root")), ("checked_at", .int(1)), ("plan_sha256", .string(String(repeating: "f", count: 64)))] {
        var changed = listedRaw, payload = try dlObject(changed["payload"])
        payload[field] = value; changed["payload"] = .object(payload)
        rejects("列表投影不能替换原下载参数："+field) { try detail.validateDownloadReference(downloadTask(changed)) }
    }
    for (field, value) in [("source_revision", RPCValue.string(String(repeating: "b", count: 40))), ("file_count", .int(2)), ("unknown", .bool(true))] {
        var changed = listedRaw, payload = try dlObject(changed["payload"]), summary = try dlObject(payload["manifest_summary"])
        summary[field] = value; payload["manifest_summary"] = .object(summary); changed["payload"] = .object(payload)
        rejects("列表清单摘要须与完整清单精确相符："+field) { try detail.validateDownloadReference(downloadTask(changed)) }
    }
    var incomplete = listedRaw, projectedPayload = try dlObject(incomplete["payload"])
    projectedPayload.removeValue(forKey: "manifest_summary"); incomplete["payload"] = .object(projectedPayload)
    rejects("列表投影缺少清单摘要不能绑定") { try detail.validateDownloadReference(downloadTask(incomplete)) }
    var extended = listedRaw, extendedPayload = try dlObject(extended["payload"])
    extendedPayload["unknown"] = .bool(true); extended["payload"] = .object(extendedPayload)
    rejects("列表投影不能忽略未知参数") { try detail.validateDownloadReference(downloadTask(extended)) }
    let continuing = try OperationSubmission(resume: resume, task: task, identity: operation.identity, controller: node(), receivedAt: received, now: received)
    expect(continuing.action == .resumeDownload && continuing.payload["task_id"] == .string(task.id) && continuing.payload.count == 3, "续传只引用原任务及原确认，不另造下载")
    let pause = try OperationSubmission(action: .pauseDownload, payload: ["task_id": .string(task.id)], identity: operation.identity, controller: node(), now: received)
    expect(pause.permitsSubmit(closedCaps) && pause.permitsWithdrawal(closedCaps), "暂停及撤销在下载关闭时仍可保护原任务")
    expect(task.canRequestCancel && task.displayName == "下载模型文件" && TaskStatusText.label("paused") == "已暂停", "暂停为可取消的非终态并显示下载名称")
    var wrong = try dlObject(fixture["paused_task"]); wrong["id"] = .string(String(repeating: "f", count: 32))
    rejects("续传不能替换原任务") { _ = try OperationSubmission(resume: resume, task: downloadTask(wrong), identity: operation.identity, controller: node(), receivedAt: received, now: received) }
    rejects("泛型续传不能绕过原任务确认") { _ = try OperationSubmission(action: .resumeDownload, payload: continuing.payload, identity: operation.identity, controller: node()) }
    let progress = try ModelDownloadProgress(task: task, checkpoints: dlObject(fixture["paused_checkpoints"]))
    expect(progress.committedBytes == 4 && progress.totalBytes == 8 && !progress.assetRegistered, "暂停只展示真实提交进度，不登记资产")
    let complete = try ModelDownloadProgress(task: downloadTask(dlObject(fixture["succeeded_task"])), checkpoints: dlObject(fixture["succeeded_checkpoints"]))
    expect(complete.assetRegistered && complete.committedBytes == 8, "下载成功结果核对原任务和独立资产引用")
    var forged = try dlObject(fixture["succeeded_checkpoints"]), result = try dlObject(forged["download-result"]); result["task_id"] = .string(String(repeating: "f", count: 32)); forged["download-result"] = .object(result)
    rejects("其他下载进度不能冒用当前任务") { _ = try ModelDownloadProgress(task: downloadTask(dlObject(fixture["succeeded_task"])), checkpoints: forged) }
    var onlyCurrent = try dlObject(fixture["succeeded_checkpoints"]); onlyCurrent.removeValue(forKey: "download-intent")
    let currentOnlyResult = try ModelDownloadProgress(task: downloadTask(dlObject(fixture["succeeded_task"])), checkpoints: onlyCurrent)
    expect(currentOnlyResult.assetRegistered, "首次发送前暂停的续传允许仅有当前意图")
    var conflicting = try dlObject(fixture["succeeded_checkpoints"]), currentIntent = try dlObject(conflicting["download-current-intent"]); currentIntent["request_sha256"] = .string(String(repeating: "f", count: 64)); conflicting["download-current-intent"] = .object(currentIntent)
    rejects("两份持久意图不能绑定不同请求") { _ = try ModelDownloadProgress(task: downloadTask(dlObject(fixture["succeeded_task"])), checkpoints: conflicting) }
    var wrongActionCheckpoint = try dlObject(fixture["succeeded_checkpoints"]), wrongActionResult = try dlObject(wrongActionCheckpoint["download-result"])
    wrongActionResult["action_id"] = .string(String(repeating: "f", count: 32)); wrongActionCheckpoint["download-result"] = .object(wrongActionResult)
    rejects("原节点动作不能被另一合法ID替换") { _ = try ModelDownloadProgress(task: downloadTask(dlObject(fixture["succeeded_task"])), checkpoints: wrongActionCheckpoint) }
    var verifyingTask = try dlObject(fixture["succeeded_task"]); verifyingTask["status"] = .string("verifying")
    let completeCheckpoint = try dlObject(fixture["succeeded_checkpoints"]), completeResult = try dlObject(completeCheckpoint["download-result"])
    for (field, value) in [("committed_bytes", RPCValue.int(4)), ("initialized", .bool(false)), ("reason", .string("insufficient_space"))] {
        var malformed = completeResult; malformed["asset_id"] = .null; malformed[field] = value; var checkpoint = completeCheckpoint; checkpoint["download-result"] = .object(malformed)
        rejects("核验中节点成功仍必须完整且无失败原因："+field) { _ = try ModelDownloadProgress(task: downloadTask(verifyingTask), checkpoints: checkpoint) }
    }
    var runningTask = try dlObject(fixture["paused_task"]); runningTask["status"] = .string("running")
    var runningResult = try dlObject(dlObject(fixture["paused_checkpoints"])["download-result"]); runningResult["node_state"] = .string("running"); var runningCheckpoint = try dlObject(fixture["paused_checkpoints"]); runningCheckpoint["download-result"] = .object(runningResult)
    rejects("节点运行中不能带暂停或失败原因") { _ = try ModelDownloadProgress(task: downloadTask(runningTask), checkpoints: runningCheckpoint) }
    var replacedTask = try dlObject(fixture["succeeded_task"]), changedPayload = try dlObject(replacedTask["payload"]), changedManifest = try dlObject(changedPayload["manifest"])
    var changedFile = plan.manifest.files[0].raw; changedFile["sha256"] = .string(String(repeating: "f", count: 64)); changedManifest["files"] = .array([.object(changedFile)]); changedPayload["manifest"] = .object(changedManifest); replacedTask["payload"] = .object(changedPayload)
    rejects("摘要和结果相同仍不能替换原任务清单文件") { _ = try ModelDownloadProgress(task: downloadTask(replacedTask), checkpoints: dlObject(fixture["succeeded_checkpoints"])) }
    let localTime = Date(timeIntervalSince1970: 2000)
    let skewedDownload = try OperationSubmission(download: plan, identity: operation.identity, controller: node(), receivedAt: localTime, now: localTime)
    let skewedResume = try OperationSubmission(resume: resume, task: task, identity: operation.identity, controller: node(), receivedAt: localTime, now: localTime)
    expect(skewedDownload.action == .downloadModel && skewedResume.action == .resumeDownload, "本机确认时限不要求Mac与节点墙钟同步")
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("spark-download-journal-"+UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700]); defer { try? FileManager.default.removeItem(at: directory) }
    let journal = SubmissionJournal(directory: directory); try journal.saveOperation(continuing)
    let restored = try SubmissionJournal(directory: directory).loadPending()
    expect(restored == .operation(continuing), "重开下载续传journal保持原键与原任务")
    let hosts = catalog.allowedHosts
    for (field, value) in [("path", RPCValue.string("../outside")), ("url", .string("https://models.example.org/file?token=secret")), ("url", .string("https://other.example.org/file")), ("size", .bool(true)), ("sha256", .string("bad"))] {
        var file = plan.manifest.files[0].raw; file[field] = value; var manifest = plan.manifest.raw; manifest["files"] = .array([.object(file)])
        rejects("导入清单拒绝越界、未登记源和非确切完整性字段："+field) { _ = try ModelDownloadManifest(raw: manifest, allowedHosts: hosts) }
    }
}
