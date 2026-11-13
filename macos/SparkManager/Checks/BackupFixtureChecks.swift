import Foundation
import SparkCore

func backupFixtureChecks(directory: URL, repository: URL, python: URL, preparing: Bool) async throws {
    let backend = directory.appendingPathComponent("backend"), journalURL = directory.appendingPathComponent("journal"), receipt = directory.appendingPathComponent("prepared.local.json")
    if preparing {
        guard !FileManager.default.fileExists(atPath: directory.path) else { throw ValidationError("原生备份验收目录已存在，不覆盖") }
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        try FileManager.default.createDirectory(at: journalURL, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    } else {
        guard FileManager.default.fileExists(atPath: backend.appendingPathComponent("control.sqlite").path), FileManager.default.fileExists(atPath: receipt.path) else { throw ValidationError("原备份数据库或回执缺失，拒绝创建替代状态") }
    }
    let program = #"""
import sys,json,os
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from controller.rpc import RPCService,Principal
service=RPCService(Path(sys.argv[2]));request=json.load(sys.stdin)
if request['method']=='fixture.run':
 service.backup_jobs.run(request['params']['task_id'],lambda _:dict(role='admin',read_only=False))
 task=service.tasks.get(request['params']['task_id'])
 if task['action']=='verify_backup' and os.environ.get('SPARK_BACKUP_FIXTURE_SWAP_VERIFICATION')=='1':
  changed=dict(version=1,id='swapped',method='tasks.submit',params=dict(key='swapped-verification',action='verify_backup',payload=task['payload']))
  alternate=service.handle(changed,Principal('different-admin','admin'))['result']
  service.backup_jobs.run(alternate['id'],lambda _:dict(role='admin',read_only=False));task=service.tasks.get(alternate['id'])
 response={'version':1,'id':request['id'],'ok':True,'result':task}
else:response=service.handle(request,Principal('backup-fixture','admin'))
print(json.dumps(response,ensure_ascii=False))
"""#
    func call<T: Decodable>(_ method: String, _ params: [String: RPCValue] = [:]) throws -> T {
        let id = UUID().uuidString, process = Process(), input = Pipe(), output = Pipe(), errors = Pipe()
        process.executableURL = python; process.arguments = ["-I", "-B", "-c", program, repository.path, backend.path]
        process.standardInput = input; process.standardOutput = output; process.standardError = errors; try process.run()
        try input.fileHandleForWriting.write(contentsOf: RPCCodec.request(id: id, method: method, params: params)); try input.fileHandleForWriting.close()
        let data = output.fileHandleForReading.readDataToEndOfFile(), failure = errors.fileHandleForReading.readDataToEndOfFile(); process.waitUntilExit()
        guard process.terminationStatus == 0 else { throw ValidationError("备份候选未完成："+String(decoding: failure, as: UTF8.self)) }
        return try RPCCodec.decode(data, requestID: id)
    }
    func record(_ url: URL, _ value: [String: Any]) throws {
        guard !FileManager.default.fileExists(atPath: url.path) else { throw ValidationError("原回执已存在，不覆盖") }
        try JSONSerialization.data(withJSONObject: value, options: [.prettyPrinted, .sortedKeys]).write(to: url, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
    }
    let journal = SubmissionJournal(directory: journalURL), caps: ControllerCapabilities = try call("system.capabilities")
    guard caps.serverVersion == "0.23.0", caps.allowsBackup(.createBackup), caps.allowsBackupDownload else { throw ValidationError("候选备份能力不匹配") }
    if preparing {
        let original = try OperationSubmission(action: .createBackup, payload: [:], identity: caps.identity,
                                               controller: NodeConnection(id: "backup-fixture", label: "备份隔离协调", host: "192.0.2.1", user: "spark"))
        try journal.saveOperation(original); try journal.confirmPendingDurable(.operation(original))
        let task: ManagedTask = try call("tasks.submit", original.parameters)
        guard task.status == "queued" else { throw ValidationError("备份受理不应伪装同步完成") }
        let _: ManagedTask = try call("fixture.run", ["task_id": .string(task.id)])
        try record(receipt, ["key": original.key, "task_id": task.id, "pid": ProcessInfo.processInfo.processIdentifier, "accepted_status": task.status, "response_suppressed": true])
        print("备份首原生进程已受理queued并完成后台等价执行；原journal保留供第二进程确认。")
        return
    }
    guard case let .operation(original) = try journal.loadPending(), original.action == .createBackup else { throw ValidationError("缺少原备份请求") }
    let prepared = try JSONSerialization.jsonObject(with: Data(contentsOf: receipt)) as? [String: Any]
    guard prepared?["key"] as? String == original.key, let pid = prepared?["pid"] as? Int, pid != Int(ProcessInfo.processInfo.processIdentifier) else { throw ValidationError("原请求键或独立进程不匹配") }
    let found: TaskLookup = try call("tasks.find", ["key": .string(original.key)])
    guard let first = found.task, first.id == prepared?["task_id"] as? String else { throw ValidationError("原备份任务编号不匹配") }
    try original.validateAccepted(first, identity: caps.identity)
    let outcome = try BackupTaskOutcome(task: first, checkpoints: call("tasks.result", ["task_id": .string(first.id)]))
    guard let artifact = outcome.artifact else { throw ValidationError("原任务没有完整归档") }
    let replay: ManagedTask = try call("tasks.submit", original.parameters)
    guard replay.id == first.id else { throw ValidationError("原请求重放新增备份任务") }
    try journal.clearPending(.operation(original))
    let output = directory.appendingPathComponent("downloaded.sparkbackup")
    try await BackupDownload.download(artifact: artifact, to: output, fetch: { offset, length in
        try call("backups.chunk", artifact.verificationPayload.merging(["offset": .int(offset), "length": .int(length)]) { _, new in new })
    })
    let verify = try OperationSubmission(action: .verifyBackup, payload: artifact.verificationPayload, identity: caps.identity, controller: original.controller)
    let current: BackupArtifact = try call("backups.get", ["backup_id": .string(artifact.id)])
    try verify.validateCurrentBackup(current); try journal.saveOperation(verify); try journal.confirmPendingDurable(.operation(verify))
    let accepted: ManagedTask = try call("tasks.submit", verify.parameters)
    try verify.validateAccepted(accepted, identity: caps.identity)
    guard accepted.status == "queued" else { throw ValidationError("核验受理不是同步完成") }
    try journal.clearPending(.operation(verify))
    let verified: ManagedTask = try call("fixture.run", ["task_id": .string(accepted.id)])
    try verify.validateAccepted(verified, identity: caps.identity)
    guard verified.id == accepted.id else { throw ValidationError("核验完成任务编号不属于原受理记录") }
    let verification = try BackupTaskOutcome(task: verified, checkpoints: call("tasks.result", ["task_id": .string(verified.id)]))
    guard verification.restoreId == verified.id, verification.backupId == artifact.id, verification.sha256 == artifact.sha256, try journal.loadPending() == nil else { throw ValidationError("隔离核验或原journal不一致") }
    try record(directory.appendingPathComponent("verified.local.json"), ["original_key": original.key, "original_task_id": first.id, "verify_task_id": verified.id, "sha256": artifact.sha256, "bytes": artifact.bytes, "prepared_pid": pid, "verified_pid": ProcessInfo.processInfo.processIdentifier, "journal_empty": true, "device_operations": 0, "services_restored": false])
    print("两个原生进程与候选RPC联调通过：同键同任务、原journal确认、逐片下载、完整读回及离线核验；设备调用0。")
}
