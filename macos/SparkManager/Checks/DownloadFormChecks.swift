import Foundation
import SparkCore

private func downloadFormFixture(_ key: String) throws -> [String: RPCValue] {
    let values = try JSONDecoder().decode([String: RPCValue].self, from: Data(downloadFixtureJSON.utf8))
    guard case let .object(raw)? = values[key] else { throw ValidationError("原下载表单夹具缺失") }; return raw
}
func downloadFormChecks() throws {
    let plan = try ModelDownloadPlan(raw: downloadFormFixture("plan")), hosts = ["models.example.org"]
    var draft = ModelDownloadDraft(manifest: plan.manifest)
    let manifest = try draft.manifest(allowedHosts: hosts)
    expect(manifest.raw == plan.manifest.raw, "逐文件表单保留完整原清单")
    let imported = try ModelDownloadDraft.importing(JSONEncoder().encode(plan.manifest.raw), allowedHosts: hosts)
    let importedManifest = try imported.manifest(allowedHosts: hosts)
    expect(importedManifest.raw == manifest.raw, "受控清单导入与逐文件表单采用同一完整性约束")
    for invalid in ["8.0", "1e3", "-1", "9223372036854775808"] {
        draft.files[0].size = invalid
        rejects("文件大小必须确切非负整数："+invalid) { _ = try draft.manifest(allowedHosts: hosts) }
    }
    rejects("清单文件导入前检查大小预算") { _ = try ModelDownloadDraft.importing(Data(repeating: 32, count: 512*1024+1), allowedHosts: hosts) }
    let controlRaw = try downloadFormFixture("resume_control"), decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    let control = try decoder.decode(ManagedTask.self, from: JSONEncoder().encode(controlRaw))
    let report: [String: RPCValue] = ["operation": .string("resume_download"), "download_task_id": control.payload["task_id"]!, "accepted": .bool(true), "download_complete": .bool(false)]
    let accepted = try ModelDownloadControlOutcome(task: control, checkpoints: ["download-control": .object(report)])
    expect(RPCValue.string(accepted.downloadTaskID) == control.payload["task_id"] && accepted.operation == .resumeDownload, "控制申请成功只关联原下载，不声称下载完成")
    for (key, value) in [("download_task_id", RPCValue.string(String(repeating: "f", count: 32))), ("download_complete", .bool(true)), ("operation", .string("pause_download"))] {
        var bad = report; bad[key] = value
        rejects("控制回执不能替换原任务或夸大完成："+key) { _ = try ModelDownloadControlOutcome(task: control, checkpoints: ["download-control": .object(bad)]) }
    }
}
func downloadPreviewTimingChecks() async throws {
    let plan = try ModelDownloadPlan(raw: downloadFormFixture("plan")), manifest = plan.manifest
    var now = Date(timeIntervalSince1970: 2000)
    let preview = try await ModelDownloadPlan.read(nodeID: "worker", rootID: "weights", manifest: manifest, identity: "uid:501", fetch: { now = now.addingTimeInterval(90); return plan }, now: { now })
    expect(preview.requestStartedAt.timeIntervalSince1970 == 2000, "下载确认窗口包括读取预览的耗时")
    rejects("90秒读取后不能再确认120秒") { _ = try OperationSubmission(download: preview.plan, identity: "uid:501", controller: node(), receivedAt: preview.requestStartedAt, now: now.addingTimeInterval(31)) }
    do {
        _ = try await ModelDownloadPlan.read(nodeID: "worker", rootID: "weights", manifest: manifest, identity: "uid:501", fetch: { now = now.addingTimeInterval(121); return plan }, now: { now })
        expect(false, "超时下载预览必须拒绝")
    } catch { expect(true, "耗时预览没有延长确认时效") }
}

func downloadJournalDeadlineChecks() throws {
    let plan = try ModelDownloadPlan(raw: downloadFormFixture("plan")), resume = try ModelDownloadResumePlan(raw: downloadFormFixture("resume_plan"))
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    let task = try decoder.decode(ManagedTask.self, from: JSONEncoder().encode(downloadFormFixture("paused_task")))
    let started = Date(timeIntervalSince1970: 2000), confirmed = started.addingTimeInterval(119)
    let operations = [try OperationSubmission(download: plan, identity: "uid:501", controller: node(), receivedAt: started, now: confirmed), try OperationSubmission(resume: resume, task: task, identity: "uid:501", controller: node(), receivedAt: started, now: confirmed)]
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("download-deadline-"+UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700]); defer { try? FileManager.default.removeItem(at: directory) }
    for operation in operations {
        let journal = SubmissionJournal(directory: directory); try journal.saveOperation(operation)
        guard case let .operation(reopened)? = try SubmissionJournal(directory: directory).loadPending() else { throw ValidationError("原确认记录未重开") }
        try reopened.validateForRetry(identity: operation.identity, now: confirmed)
        rejects("119秒确认后121秒重开仍须拒绝未受理重发："+operation.action.rawValue) { try reopened.validateForRetry(identity: operation.identity, now: started.addingTimeInterval(121)) }
        expect(reopened.createdAt == started, "主记录持久保留原预览计时起点")
        try journal.clearPending(.operation(reopened))
    }
}
