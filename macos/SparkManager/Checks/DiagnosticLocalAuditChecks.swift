import Foundation
import Darwin
import SparkCore

@MainActor
func diagnosticLocalAuditChecks() async throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("spark-diagnostic-local-" + UUID().uuidString)
    defer { try? FileManager.default.removeItem(at: root) }
    let store = try DiagnosticLocalAuditStore(directory: root)
    let reference = try DiagnosticLocalReference(controller: node(), identity: "uid:PRIVATE_IDENTITY", taskId: String(repeating: "a", count: 32), packageSha256: String(repeating: "b", count: 64))
    var renamed = node(); renamed.label = "不同显示名称"
    let same = try DiagnosticLocalReference(controller: renamed, identity: "uid:PRIVATE_IDENTITY", taskId: reference.taskId, packageSha256: reference.packageSha256)
    let other = try DiagnosticLocalReference(controller: node(), identity: "uid:other", taskId: reference.taskId, packageSha256: reference.packageSha256)
    let historyScope = try DiagnosticLocalReference.scope(controller: node(), identity: "uid:PRIVATE_IDENTITY")
    expect(historyScope == reference.scopeKey, "重启后可按原连接身份查询本机历史，无须伪造预览引用")
    expect(reference == same && reference.scopeKey != other.scopeKey, "本机诊断范围绑定真实连接和身份，不绑定显示名称")
    rejects("本机诊断引用拒绝非原任务编号") { _ = try DiagnosticLocalReference(controller: node(), identity: "uid:501", taskId: "wrong", packageSha256: reference.packageSha256) }
    rejects("本机诊断引用拒绝无效包摘要") { _ = try DiagnosticLocalReference(controller: node(), identity: "uid:501", taskId: reference.taskId, packageSha256: "wrong") }
    rejects("未记录原预览不能开始导出") { _ = try store.beginExport(reference, now: 100) }
    let preview = try store.recordPreview(reference, now: 100)
    expect(preview.operation == .previewPrepared && preview.exportId == nil && preview.seq == 1, "预览发布前持久保存原任务和筛选包摘要")
    let intent = try store.beginExport(reference, now: 101)
    let unresolved = try store.load(scopeKey: reference.scopeKey)
    expect(unresolved?.unconfirmedExports.map(\.id) == [intent.id], "导出意图落盘后保持未确认，不推断文件已经保存")
    let saved = try store.finishExport(intent, result: .saved, now: 102)
    let repeated = try store.finishExport(intent, result: .saved, now: 103)
    expect(saved == repeated && saved.operation == .exportSaved, "原导出相同结果幂等，不能生成两条成功回执")
    rejects("原导出不能被改写为相反结果") { _ = try store.finishExport(intent, result: .writeFailed, now: 104) }
    let ledger = try store.load(scopeKey: reference.scopeKey)
    expect(ledger?.entries.count == 3 && ledger?.unconfirmedExports.isEmpty == true, "预览、原意图和成功结果形成同一导出链")
    let bytes = try Data(contentsOf: store.fileURL(scopeKey: reference.scopeKey))
    let raw = String(decoding: bytes, as: UTF8.self)
    expect(!raw.contains(node().host) && !raw.contains(node().user) && !raw.contains("PRIVATE_IDENTITY"), "本机访问记录不保存主机地址、用户名或认证身份原文")
    let attributes = try FileManager.default.attributesOfItem(atPath: store.fileURL(scopeKey: reference.scopeKey).path)
    expect(attributes[.posixPermissions] as? Int == 0o600, "本机访问文件权限为600")
    let reopened = try DiagnosticLocalAuditStore(directory: root).load(scopeKey: reference.scopeKey)
    expect(reopened == ledger, "重开只读取原审计，不补写导出结果")
    rejects("不同认证范围不能完成原导出") { _ = try store.beginExport(other, now: 105) }
    var unsupported = try JSONSerialization.jsonObject(with: bytes) as! [String: Any]
    unsupported["schemaVersion"] = 2
    let future = try JSONSerialization.data(withJSONObject: unsupported, options: [.sortedKeys])
    try future.write(to: store.fileURL(scopeKey: reference.scopeKey))
    rejects("未来本机审计格式不能被新预览覆盖") { _ = try store.recordPreview(reference, now: 106) }
    let retained = try Data(contentsOf: store.fileURL(scopeKey: reference.scopeKey))
    expect(retained == future, "未知格式拒绝后保留原文件字节")
    try bytes.write(to: store.fileURL(scopeKey: reference.scopeKey))

    var calls: [String] = []
    let delivered = try await DiagnosticExportDispatcher.export(reference: reference,
        begin: { value in calls.append("begin"); return try store.beginExport(value, now: 110) },
        finish: { original, result in calls.append(result.rawValue); _ = try store.finishExport(original, result: result, now: 111) },
        check: { calls.append("check") }, write: {
            let during = try store.load(scopeKey: reference.scopeKey)
            expect(during?.unconfirmedExports.count == 1, "文件写入回调前独立读取已确认原导出意图")
            calls.append("write")
        })
    expect(delivered.state == .saved && delivered.auditConfirmed && calls == ["begin", "check", "write", "saved"], "完整导出先意图、再检查和写入、最后记成功")
    var forbiddenWrite = false
    let cancelled = try await DiagnosticExportDispatcher.export(reference: reference,
        begin: { try store.beginExport($0, now: 120) },
        finish: { _ = try store.finishExport($0, result: $1, now: 121) },
        check: { throw CancellationError() }, write: { forbiddenWrite = true })
    expect(cancelled.state == .cancelledBeforeWrite && cancelled.auditConfirmed && !forbiddenWrite, "取消或原上下文变化在写文件前停止，并记原意图结果")
    let failed = try await DiagnosticExportDispatcher.export(reference: reference,
        begin: { try store.beginExport($0, now: 130) },
        finish: { _ = try store.finishExport($0, result: $1, now: 131) },
        check: {}, write: { throw ValidationError("WRITE_FAILURE_PRIVATE_PATH") })
    expect(failed.state == .writeFailed && failed.auditConfirmed, "文件写入异常与成功分开记录，不宣称文件不存在")
    let ambiguous = try await DiagnosticExportDispatcher.export(reference: reference,
        begin: { try store.beginExport($0, now: 140) },
        finish: { _, _ in throw ValidationError("AUDIT_RECEIPT_FAILURE") }, check: {}, write: {})
    let pending = try store.load(scopeKey: reference.scopeKey)
    expect(ambiguous.state == .saved && !ambiguous.auditConfirmed && pending?.unconfirmedExports.count == 1, "文件已核对但访问回执失败时保留原未确认意图，不谎称写入失败")
    let afterFailures = try Data(contentsOf: store.fileURL(scopeKey: reference.scopeKey))
    expect(!String(decoding: afterFailures, as: UTF8.self).contains("PRIVATE_PATH"), "审计失败记录仅含固定结果，不复制文件路径或原始错误")
    var wroteWithoutIntent = false
    do {
        _ = try await DiagnosticExportDispatcher.export(reference: reference,
            begin: { _ in throw ValidationError("不能持久原意图") }, finish: { _, _ in }, check: {}, write: { wroteWithoutIntent = true })
    } catch {}
    expect(!wroteWithoutIntent, "意图持久未确认时绝不开始文件写入")

    let syncFailure = try DiagnosticLocalAuditStore(directory: root, synchronizeDirectory: { _ in -1 })
    rejects("目录同步失败不能报预览审计已确认") { _ = try syncFailure.recordPreview(reference, now: 150) }
    let afterSyncFailure = try store.load(scopeKey: reference.scopeKey)
    expect(afterSyncFailure?.entries.last?.operation == .previewPrepared, "同步歧义仍保留可能已经落盘的记录，不倒退覆盖")
    var gaps: [String] = []
    let uncertain = try store.beginExport(reference, now: 151)
    rejects("终态目录同步失败时不能报告确认成功") { _ = try syncFailure.finishExport(uncertain, result: .saved, now: 152) }
    var stillRejected = false
    do { _ = try syncFailure.finishExport(uncertain, result: .saved, now: 153) } catch { stillRejected = true }
    if !stillRejected { gaps.append("重复终态跳过仍失败的目录同步") }
    var confirmations = 0
    let confirming = try DiagnosticLocalAuditStore(directory: root, synchronizeDirectory: { fd in confirmations += 1; return fsync(fd) })
    _ = try confirming.finishExport(uncertain, result: .saved, now: 154)
    if confirmations != 1 { gaps.append("同步恢复后未实际确认原终态") }
    let budgetRoot = root.appendingPathComponent("capacity")
    let budget = try DiagnosticLocalAuditStore(directory: budgetRoot)
    let originalDocument = try JSONSerialization.jsonObject(with: bytes) as! [String: Any]
    let previewTemplate = (originalDocument["entries"] as! [[String: Any]])[0]
    func seedCapacity(_ count: Int) throws {
        var document = originalDocument
        document["highWatermark"] = count
        document["entries"] = (1...count).map { seq -> [String: Any] in
            var row = previewTemplate; row["seq"] = seq; row["id"] = String(format: "%032x", seq); return row
        }
        let path = budget.fileURL(scopeKey: reference.scopeKey)
        try JSONSerialization.data(withJSONObject: document, options: [.sortedKeys]).write(to: path)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: path.path)
    }
    try seedCapacity(4095)
    var wroteAtCapacity = false
    do {
        _ = try await DiagnosticExportDispatcher.export(reference: reference,
            begin: { try budget.beginExport($0, now: 160) }, finish: { _ = try budget.finishExport($0, result: $1, now: 161) },
            check: {}, write: { wroteAtCapacity = true })
    } catch {}
    if wroteAtCapacity { gaps.append("没有终态空间仍开始文件写入") }
    try seedCapacity(4094)
    let lastIntent = try budget.beginExport(reference, now: 170)
    var reservationKept = false
    do { _ = try budget.recordPreview(reference, now: 171) } catch { reservationKept = true }
    if !reservationKept { gaps.append("并发预览耗尽原导出终态预留") }
    do {
        _ = try budget.finishExport(lastIntent, result: .saved, now: 172)
        let full = try budget.load(scopeKey: reference.scopeKey)
        if full?.entries.count != 4096 || full?.unconfirmedExports.isEmpty != true { gaps.append("最后原意图没有保留终态") }
    } catch { gaps.append("最后原意图无法写入终态") }
    expect(gaps.isEmpty, "本机诊断持久与容量矩阵：" + gaps.joined(separator: "；"))
    let work = AlertNotificationWork(); work.start()
    var releaseWrite: CheckedContinuation<Void, Never>?, inFlightOutcome: DiagnosticExportOutcome?
    let operation = Task { @MainActor in
        await work.perform {
            inFlightOutcome = try? await DiagnosticExportDispatcher.export(reference: reference,
                begin: { try store.beginExport($0, now: 180) }, finish: { _ = try store.finishExport($0, result: $1, now: 181) },
                check: { try Task.checkCancellation() }, write: { await withCheckedContinuation { releaseWrite = $0 } })
        }
    }
    for _ in 0..<100 {
        if releaseWrite != nil { break }
        try await Task.sleep(nanoseconds: 10_000_000)
    }
    expect(releaseWrite != nil, "所属导出工作已进入原文件写入阶段")
    let stopped = work.stop(), stoppedAt = ProcessInfo.processInfo.systemUptime
    var released = false
    let finishWrite = Task { @MainActor in
        try? await Task.sleep(nanoseconds: 80_000_000); released = true; releaseWrite?.resume()
    }
    await stopped?.value
    let wasStarted = await operation.value
    await finishWrite.value
    expect(wasStarted && released && ProcessInfo.processInfo.systemUptime - stoppedAt >= 0.05 && inFlightOutcome?.state == .saved && inFlightOutcome?.auditConfirmed == true, "退出等待原写入及审计收尾，取消不把已保存文件改称失败")
    var startedAfterStop = false
    let acceptedAfterStop = await work.perform { startedAfterStop = true }
    expect(!acceptedAfterStop && !startedAfterStop, "退出后不再受理新的诊断工作")
    let locked = open(root.appendingPathComponent("diagnostic-access.lock").path, O_RDWR | O_NOFOLLOW)
    guard locked >= 0 else { fatalError("验收无法打开原锁") }
    defer { close(locked) }
    guard flock(locked, LOCK_EX | LOCK_NB) == 0 else { fatalError("验收无法占用原锁") }
    rejects("其他实例占用时拒绝覆盖访问历史") { _ = try store.recordPreview(reference, now: 160) }
    _ = flock(locked, LOCK_UN)
}
