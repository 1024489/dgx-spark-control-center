import Foundation
import SparkCore

func storageFixtureChecks(directory: URL, repository: URL, python: URL, preparing: Bool) throws {
    let backend = directory.appendingPathComponent("backend"), journalURL = directory.appendingPathComponent("journal"), receipt = directory.appendingPathComponent("prepared.local.json")
    if preparing {
        guard !FileManager.default.fileExists(atPath: directory.path) else { throw ValidationError("存储验收目录已存在，不覆盖") }
        try FileManager.default.createDirectory(at: journalURL, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    } else { guard FileManager.default.fileExists(atPath: receipt.path), FileManager.default.fileExists(atPath: backend.appendingPathComponent("control.sqlite").path) else { throw ValidationError("原存储回执或数据库缺失，不创建替代状态") } }
    let program = #"""
import sys,json,os
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from controller.rpc import RPCService,Principal
service=RPCService(Path(sys.argv[2]));request=json.load(sys.stdin)
if request['method']=='fixture.run':
 task=service.tasks.get(request['params']['task_id'])
 jobs=service.storage_jobs if task['action']=='cleanup_backup' else service.backup_jobs
 jobs.run(task['id'],lambda _:dict(role='admin',read_only=False))
 response=dict(version=1,id=request['id'],ok=True,result=service.tasks.get(task['id']))
else:response=service.handle(request,Principal('storage-fixture','admin'))
if request['method']=='tasks.result' and os.environ.get('SPARK_STORAGE_FIXTURE_SWAP_RESULT')=='1' and 'storage_cleanup' in response.get('result',{}):response['result']['storage_cleanup']['backup_id']='f'*32
print(json.dumps(response,ensure_ascii=False))
"""#
    func call<T: Decodable>(_ method: String, _ params: [String: RPCValue] = [:]) throws -> T {
        let id = UUID().uuidString, process = Process(), input = Pipe(), output = Pipe(), errors = Pipe()
        process.executableURL = python; process.arguments = ["-I", "-B", "-c", program, repository.path, backend.path]
        process.standardInput = input; process.standardOutput = output; process.standardError = errors; try process.run()
        try input.fileHandleForWriting.write(contentsOf: RPCCodec.request(id: id, method: method, params: params)); try input.fileHandleForWriting.close()
        let data = output.fileHandleForReading.readDataToEndOfFile(), failure = errors.fileHandleForReading.readDataToEndOfFile(); process.waitUntilExit()
        guard process.terminationStatus == 0 else { throw ValidationError("存储候选未完成："+String(decoding: failure, as: UTF8.self)) }
        return try RPCCodec.decode(data, requestID: id)
    }
    func record(_ url: URL, _ value: [String: Any]) throws {
        guard !FileManager.default.fileExists(atPath: url.path) else { throw ValidationError("原存储回执已存在，不覆盖") }
        try JSONSerialization.data(withJSONObject: value, options: [.prettyPrinted, .sortedKeys]).write(to: url, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
    }
    let caps: ControllerCapabilities = try call("system.capabilities"), journal = SubmissionJournal(directory: journalURL)
    guard caps.serverVersion == "0.24.0", caps.allowsStorageRead, caps.allowsStorageCleanup else { throw ValidationError("候选存储能力不匹配") }
    if preparing {
        func create() throws -> BackupArtifact {
            let op = try OperationSubmission(action: .createBackup, payload: [:], identity: caps.identity, controller: node())
            try journal.saveOperation(op); try journal.confirmPendingDurable(.operation(op))
            let task: ManagedTask = try call("tasks.submit", op.parameters); try op.validateAccepted(task, identity: caps.identity); try journal.clearPending(.operation(op))
            let completed: ManagedTask = try call("fixture.run", ["task_id": .string(task.id)]); try op.validateAccepted(completed, identity: caps.identity)
            guard completed.id == task.id, let artifact = try BackupTaskOutcome(task: completed, checkpoints: call("tasks.result", ["task_id": .string(task.id)])).artifact else { throw ValidationError("原创建任务没有归档") }; return artifact
        }
        let first = try create(), retained = try create(), summary: StorageSummary = try call("storage.summary"), page: StoragePage = try call("storage.list", ["limit": .int(50)])
        guard summary.registeredBackups == 2, let item = page.items.first(where: { $0.id == first.id }) else { throw ValidationError("原存储清单未包含两份备份") }
        let protected: StorageCleanupPlan = try call("storage.cleanup.preview", retained.verificationPayload)
        guard !protected.eligible, protected.reasons.contains("latest_backup") else { throw ValidationError("最新备份未受保护") }
        let _: BackupChunk = try call("backups.chunk", retained.verificationPayload.merging(["offset": .int(0), "length": .int(100)]) { _, new in new })
        let downloaded: StorageCleanupPlan = try call("storage.cleanup.preview", retained.verificationPayload)
        guard !downloaded.eligible, !downloaded.references.isEmpty else { throw ValidationError("真实分片访问未产生保护引用") }
        let plan: StorageCleanupPlan = try call("storage.cleanup.preview", first.verificationPayload)
        let operation = try OperationSubmission(cleanup: plan, artifact: item, identity: caps.identity, controller: node(), receivedAt: Date())
        try operation.validateStoragePreview(plan); try journal.saveOperation(operation); try journal.confirmPendingDurable(.operation(operation))
        let task: ManagedTask = try call("tasks.submit", operation.parameters); try operation.validateAccepted(task, identity: caps.identity)
        guard task.status == "queued" else { throw ValidationError("清理受理不应伪装同步完成") }
        let completed: ManagedTask = try call("fixture.run", ["task_id": .string(task.id)]); try operation.validateAccepted(completed, identity: caps.identity)
        guard completed.id == task.id else { throw ValidationError("清理完成编号不属于原受理任务") }
        try record(receipt, ["key": operation.key, "task_id": task.id, "backup_id": item.id, "sha256": item.sha256, "retained_backup_id": retained.id, "plan_sha256": plan.planSha256, "pid": ProcessInfo.processInfo.processIdentifier, "accepted_status": task.status, "response_suppressed": true])
        print("首原生进程已完成清理及真实下载引用检查；原journal保留供第二进程核对。")
        return
    }
    guard case let .operation(original) = try journal.loadPending(), original.action == .cleanupBackup else { throw ValidationError("原清理请求缺失") }
    let before = try JSONSerialization.jsonObject(with: Data(contentsOf: receipt)) as? [String: Any]
    guard let pid = before?["pid"] as? Int, pid != Int(ProcessInfo.processInfo.processIdentifier), before?["key"] as? String == original.key else { throw ValidationError("原请求键或独立进程不匹配") }
    let found: TaskLookup = try call("tasks.find", ["key": .string(original.key)])
    guard let task = found.task, task.id == before?["task_id"] as? String else { throw ValidationError("没有找到原清理任务") }
    try original.validateAccepted(task, identity: caps.identity)
    let outcome = try StorageCleanupOutcome(task: task, checkpoints: call("tasks.result", ["task_id": .string(task.id)]))
    guard outcome.backupId == before?["backup_id"] as? String, outcome.sha256 == before?["sha256"] as? String else { throw ValidationError("清理结果不是原归档") }
    let replay: ManagedTask = try call("tasks.submit", original.parameters)
    try original.validateAccepted(replay, identity: caps.identity)
    guard replay.id == task.id else { throw ValidationError("原清理重放新增了任务") }
    let page: StoragePage = try call("storage.list", ["limit": .int(50)])
    guard page.items.count == 2, page.items.first(where: { $0.id == outcome.backupId })?.state == "removed", page.items.first(where: { $0.id == before?["retained_backup_id"] as? String })?.state == "available" else { throw ValidationError("删除与保留文件状态不匹配") }
    try journal.clearPending(.operation(original))
    try record(directory.appendingPathComponent("verified.local.json"), ["key": original.key, "task_id": task.id, "backup_id": outcome.backupId, "sha256": outcome.sha256, "removed_bytes": outcome.removedBytes, "prepared_pid": pid, "verified_pid": ProcessInfo.processInfo.processIdentifier, "journal_empty": try journal.loadPending() == nil, "device_operations": 0])
    print("两个原生进程存储联调通过：原指纹、原请求/任务、最新及下载保护、清理结果和重放核对；未操作设备。")
}
