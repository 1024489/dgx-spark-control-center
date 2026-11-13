import Foundation
import CryptoKit
import Darwin
import SparkCore

func backupHash(_ data: Data) -> String { SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() }
func backupFixture(_ data: Data = Data("archive".utf8), seq: Int = 1, id: String = String(repeating: "a", count: 32)) -> [String: RPCValue] {
    let hash = backupHash(data)
    return ["seq": .int(seq), "owner": .string("uid:501"), "backup_id": .string(id), "sha256": .string(hash), "bytes": .int(data.count), "credentials_included": .bool(false), "contains_private_configuration": .bool(true), "manifest": .object([
        "format_version": .int(1), "backup_id": .string(id), "created_at": .number(100), "backup_component_version": .string("0.23.0"), "source_component": .null, "credentials_included": .bool(false),
        "files": .object(["control.sqlite": .object(["bytes": .int(1), "sha256": .string(hash)])]), "tables": .object(["tasks": .object(["rows": .int(0), "sha256": .string(hash)])])])]
}
func backupCaps(_ role: String = "admin", actions: [String] = ["create_backup", "verify_backup"], download: Bool = true) throws -> ControllerCapabilities {
    try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "c", "ok": true, "result": ["protocol_version": 1, "server_version": "0.23.0", "identity": "uid:501", "role": role, "author_modes": false, "execute_modes": false, "inspect": true, "backups": true, "backup_task_actions": actions, "backup_download": download, "backup_chunk_bytes": 65536]]), requestID: "c")
}
func backupChunk(_ data: Data, artifact: BackupArtifact, offset: Int, count: Int) throws -> BackupChunk {
    let chunk = data.subdata(in: offset..<min(offset+count, data.count))
    return try BackupChunk(raw: ["backup_id": .string(artifact.id), "sha256": .string(artifact.sha256), "offset": .int(offset), "bytes": .int(chunk.count), "total_bytes": .int(data.count), "eof": .bool(offset+chunk.count == data.count), "data_base64": .string(chunk.base64EncodedString()), "chunk_sha256": .string(backupHash(chunk))])
}
func backupChecks() throws {
    let raw = backupFixture(), artifact = try BackupArtifact(raw: raw)
    expect(artifact.id == String(repeating: "a", count: 32) && artifact.createdAt == 100, "备份身份与创建时间来自原清单")
    for (key, value) in [("bytes", RPCValue.int(1_090_519_041)), ("credentials_included", .bool(true)), ("contains_private_configuration", .bool(false)), ("sha256", .string("bad")), ("backup_id", .string("../bad")), ("seq", .int(0))] {
        var bad = raw; bad[key] = value
        rejects("备份拒绝错误大小、身份和敏感状态："+key) { _ = try BackupArtifact(raw: bad) }
    }
    let page = try BackupPage(raw: ["schema_version": .int(1), "items": .array([.object(raw)]), "next_before": .int(1)])
    try page.validate(limit: 20, before: 2)
    rejects("备份分页必须早于原游标") { try page.validate(limit: 20, before: 1) }
    rejects("重复备份不可展示") { _ = try BackupPage(raw: ["schema_version": .int(1), "items": .array([.object(raw), .object(raw)]), "next_before": .null]) }
    let generation = UUID(), scope = BackupTransferScope(controller: node(), identity: "uid:501", generation: generation)
    expect(scope.matches(controller: node(), identity: "uid:501", generation: generation), "下载展示绑定原连接身份及代际")
    expect(!scope.matches(controller: node(), identity: "uid:502", generation: generation), "切身份不能展示旧下载结果")
    expect(!scope.matches(controller: node(), identity: "uid:501", generation: UUID()), "重开连接代际不能接收旧回填")
    var other = node(); other.host = "192.0.2.200"
    expect(!scope.matches(controller: other, identity: "uid:501", generation: generation), "切协调节点不能展示旧下载结果")
    let caps = try backupCaps(), viewer = try backupCaps("viewer"), missing = try backupCaps(actions: [])
    let create = try OperationSubmission(action: .createBackup, payload: [:], identity: "uid:501", controller: node())
    let verify = try OperationSubmission(action: .verifyBackup, payload: artifact.verificationPayload, identity: "uid:501", controller: node())
    expect(create.permitsSubmit(caps) && verify.permitsWithdrawal(caps), "备份提交与撤销走原管理员统一槽位")
    expect(!create.permitsSubmit(viewer) && !create.permitsSubmit(missing), "缺管理员或明确动作能力不能提交")
    expect(caps.allowsBackupDownload && !viewer.allowsBackupDownload, "下载同样要求明确管理员能力")
    let old: ControllerCapabilities = try RPCCodec.decode(Data("{\"version\":1,\"id\":\"c\",\"ok\":true,\"result\":{\"protocol_version\":1,\"server_version\":\"0.17.0\",\"identity\":\"uid:501\",\"role\":\"admin\",\"author_modes\":false,\"execute_modes\":false,\"inspect\":true}}".utf8), requestID: "c")
    expect(old.backups == nil && !old.allowsBackupDownload && !create.permitsSubmit(old), "旧协调服务缺能力不当作空备份或可写")
    rejects("创建备份只接受精确空参数") { _ = try OperationSubmission(action: .createBackup, payload: ["path": .string("/tmp")], identity: "uid:501", controller: node()) }
    try verify.validateCurrentBackup(artifact)
    rejects("核验重试不能跟随别的包") { try verify.validateCurrentBackup(BackupArtifact(raw: backupFixture(id: String(repeating: "b", count: 32)))) }
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("backup-journal-"+UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700]); defer { try? FileManager.default.removeItem(at: directory) }
    try SubmissionJournal(directory: directory).saveOperation(verify)
    let pending = try SubmissionJournal(directory: directory).loadPending()
    expect(pending == .operation(verify), "备份重开仍保留原键、原包和摘要")
    func task(_ operation: OperationSubmission, status: String = "succeeded", id: String? = nil) throws -> ManagedTask {
        try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version": 1, "id": "c", "ok": true, "result": ["id": id ?? artifact.id, "actor": operation.identity, "idem_key": operation.key, "action": operation.action.rawValue, "created_at": 90, "status": status, "payload": JSONSerialization.jsonObject(with: JSONEncoder().encode(operation.payload))]]), requestID: "c")
    }
    try create.validateAccepted(task(create, status: "queued"), identity: create.identity)
    let result = try BackupTaskOutcome(task: task(create), checkpoints: ["backup": .object(["operation": .string("create_backup"), "artifact": .object(raw)])])
    expect(result.artifact?.id == artifact.id, "异步备份完成时间无需等于任务入队时间")
    rejects("未成功任务不能展示完成产物") { _ = try BackupTaskOutcome(task: task(create, status: "queued"), checkpoints: ["backup": .object(["operation": .string("create_backup"), "artifact": .object(raw)])]) }
    let restoreID = String(repeating: "b", count: 32)
    var report: [String: RPCValue] = ["verified": .bool(true), "backup_id": .string(artifact.id), "sha256": .string(artifact.sha256), "tables": .object([:]), "services_restored": .bool(false), "restore_id": .string(restoreID)]
    let outcome = try BackupTaskOutcome(task: task(verify, id: restoreID), checkpoints: ["backup_verification": .object(report)])
    expect(outcome.restoreId == restoreID && outcome.artifact == nil, "隔离核验结果保留原恢复编号且不冒称恢复服务")
    report["services_restored"] = .bool(true)
    rejects("离线核验不能宣称业务恢复") { _ = try BackupTaskOutcome(task: task(verify, id: restoreID), checkpoints: ["backup_verification": .object(report)]) }
    let bytes = Data("archive".utf8), chunk = try backupChunk(bytes, artifact: artifact, offset: 0, count: 65536)
    let validated = try chunk.validatedData(for: artifact, offset: 0, requestedLength: 65536)
    expect(validated == bytes, "分片核对原包、范围、摘要和EOF")
    rejects("分片不能错位拼接") { _ = try chunk.validatedData(for: artifact, offset: 1, requestedLength: 65536) }
    rejects("分片请求不能超过64KiB") { _ = try chunk.validatedData(for: artifact, offset: 0, requestedLength: 65537) }
}

func backupDownloadChecks() async throws {
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("backup-download-"+UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700]); defer { try? FileManager.default.removeItem(at: directory) }
    let data = Data(repeating: 97, count: 150_001), artifact = try BackupArtifact(raw: backupFixture(data))
    let url = directory.appendingPathComponent("saved.sparkbackup")
    try await BackupDownload.download(artifact: artifact, to: url, fetch: { offset, length in try backupChunk(data, artifact: artifact, offset: offset, count: length) })
    let saved = try Data(contentsOf: url)
    expect(saved == data, "备份流式三分片写入并完整读回")
    let permissions = try FileManager.default.attributesOfItem(atPath: url.path)[.posixPermissions] as? NSNumber
    expect(permissions?.intValue == 0o600, "下载私有配置文件权限600")
    do { try await BackupDownload.download(artifact: artifact, to: url, fetch: { _, _ in throw ValidationError("不能覆盖") }); expect(false, "已有文件必须拒绝") } catch { let existing = try Data(contentsOf: url); expect(existing == data, "已有目标完整保留") }
    for cancelled in [false, true] {
        let failed = directory.appendingPathComponent(cancelled ? "cancelled.sparkbackup" : "failed.sparkbackup")
        do {
            try await BackupDownload.download(artifact: artifact, to: failed, fetch: { offset, length in
                if offset > 0 { if cancelled { throw CancellationError() }; throw ValidationError("传输中断") }
                return try backupChunk(data, artifact: artifact, offset: offset, count: length)
            })
            expect(false, "中断不能发布文件")
        } catch { expect(!FileManager.default.fileExists(atPath: failed.path), "中断或取消不发布部分文件") }
    }
    let selected = ProcessInfo.processInfo.environment["SPARK_BACKUP_CASE"]
    for manipulation in selected.map({ [$0] }) ?? ["replace", "modify", "permissions", "cancel"] {
        let substituted = directory.appendingPathComponent(manipulation+".sparkbackup")
        var complete = false
        let download = Task {
            try await BackupDownload.download(artifact: artifact, to: substituted, fetch: { offset, length in
                try backupChunk(data, artifact: artifact, offset: offset, count: length)
            }, check: {
                if complete {
                    if manipulation == "cancel" { withUnsafeCurrentTask { $0?.cancel() }; return }
                    let name = try FileManager.default.contentsOfDirectory(atPath: directory.path).first { $0.hasPrefix(".spark-backup-") }!
                    let stage = directory.appendingPathComponent(name), file = stage.appendingPathComponent("archive.partial")
                    if manipulation == "permissions" { try FileManager.default.setAttributes([.posixPermissions: 0o777], ofItemAtPath: stage.path) }
                    else if manipulation == "modify" {
                        let handle = try FileHandle(forWritingTo: file); defer { try? handle.close() }
                        try handle.write(contentsOf: Data(repeating: 120, count: data.count)); try handle.synchronize()
                    } else { try FileManager.default.removeItem(at: file); try Data("substituted".utf8).write(to: file) }
                }
            }, progress: { done, total in complete = done == total })
        }
        do { try await download.value; expect(false, "发布必须拒绝最终等待期间变化或取消："+manipulation) }
        catch { expect(!FileManager.default.fileExists(atPath: substituted.path), "最终核对失败不发布："+manipulation) }
    }
    let remaining = try FileManager.default.contentsOfDirectory(atPath: directory.path)
    expect(remaining == ["saved.sparkbackup"], "下载结束不残留临时文件或目录")
}

func backupScheduleChecks() throws {
    let document: [String: RPCValue] = ["name": .string("每日管理备份"), "description": .string(""), "action": .string("create_backup"), "payload": .object([:]), "first_run_at": .number(2_000_000_000), "interval_seconds": .int(86400), "timezone": .string("Asia/Shanghai"), "enabled": .bool(true), "grace_seconds": .int(60)]
    try ScheduledDefinition.validateDocument(document)
    expect(true, "预约支持管理员精确空参数备份")
}

func backupReadbackChecks() async throws {
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("backup-readback-"+UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700]); defer { try? FileManager.default.removeItem(at: directory) }
    let data = Data(repeating: 97, count: 32*1024*1024), artifact = try BackupArtifact(raw: backupFixture(data))
    let output = directory.appendingPathComponent("readback.sparkbackup"), changed = DispatchSemaphore(value: 0), ended = DispatchSemaphore(value: 0)
    var rejected = false
    do {
        try await BackupDownload.download(artifact: artifact, to: output, fetch: { offset, length in
            try backupChunk(data, artifact: artifact, offset: offset, count: length)
        }, progress: { done, total in
            guard done == total else { return }
            let stageName = try! FileManager.default.contentsOfDirectory(atPath: directory.path).first { $0.hasPrefix(".spark-backup-") }!
            let path = directory.appendingPathComponent(stageName).appendingPathComponent("archive.partial").path
            var info = stat(); guard lstat(path, &info) == 0 else { return }
            let descriptor = (3..<1024).first { fd in
                var candidate = stat()
                return fstat(Int32(fd), &candidate) == 0 && candidate.st_dev == info.st_dev && candidate.st_ino == info.st_ino && lseek(Int32(fd), 0, SEEK_CUR) == total
            }
            guard let descriptor else { return }
            Thread.detachNewThread {
                defer { ended.signal() }
                let writer = open(path, O_WRONLY | O_NOFOLLOW); guard writer >= 0 else { return }; defer { close(writer) }
                let deadline = ProcessInfo.processInfo.systemUptime+2
                while ProcessInfo.processInfo.systemUptime < deadline {
                    let position = lseek(Int32(descriptor), 0, SEEK_CUR)
                    if position > 0 && position < total {
                        var byte: UInt8 = 120
                        if pwrite(writer, &byte, 1, 0) == 1 { _ = fsync(writer); changed.signal() }
                        return
                    }
                    usleep(10)
                }
            }
        })
    } catch { rejected = true }
    guard ended.wait(timeout: .now()+3) == .success, changed.wait(timeout: .now()+1) == .success else { throw ValidationError("并发读回夹具没有实际改写已读前缀，不能作为验证证据") }
    expect(rejected && !FileManager.default.fileExists(atPath: output.path), "读回期间已读前缀被改写不能发布成功")
}
