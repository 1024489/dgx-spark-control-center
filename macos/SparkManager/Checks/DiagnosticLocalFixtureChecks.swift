import Foundation
import CryptoKit
import SparkCore

func diagnosticLocalFixtureChecks(directory: URL, preparing: Bool) throws {
    let reference = try DiagnosticLocalReference(controller: node(), identity: "diagnostic-local-fixture", taskId: String(repeating: "a", count: 32), packageSha256: String(repeating: "b", count: 64))
    let manifestURL = directory.appendingPathComponent("prepared.local.json")
    let stateURL = directory.appendingPathComponent("diagnostic-access-" + reference.scopeKey + ".local.json")
    if preparing {
        guard !FileManager.default.fileExists(atPath: directory.path) else { throw ValidationError("本机诊断验收目录已存在，不覆盖") }
    } else {
        guard FileManager.default.fileExists(atPath: manifestURL.path), FileManager.default.fileExists(atPath: stateURL.path) else { throw ValidationError("原本机诊断意图或验收缺失，不创建替代状态") }
    }
    let store = try DiagnosticLocalAuditStore(directory: directory)
    func sha(_ data: Data) -> String { SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() }
    func write(_ value: [String: Any], to url: URL) throws {
        guard !FileManager.default.fileExists(atPath: url.path) else { throw ValidationError("本机诊断验收回执已存在，不覆盖") }
        try JSONSerialization.data(withJSONObject: value, options: [.sortedKeys]).write(to: url, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
        let file = try FileHandle(forWritingTo: url); try file.synchronize(); try file.close()
    }
    if preparing {
        _ = try store.recordPreview(reference, now: 100)
        let intent = try store.beginExport(reference, now: 101)
        guard let ledger = try store.load(scopeKey: reference.scopeKey), ledger.entries.count == 2,
              ledger.unconfirmedExports.map(\.id) == [intent.id] else { throw ValidationError("原导出意图未确认持久") }
        try write(["scope": reference.scopeKey, "task_id": reference.taskId, "package_sha256": reference.packageSha256,
                   "export_id": intent.id, "pid": ProcessInfo.processInfo.processIdentifier, "sha256": sha(Data(contentsOf: stateURL))], to: manifestURL)
        print("首原生进程持久保存原预览和导出意图后退出；未执行诊断文件写入。")
        return
    }
    let manifest = try JSONSerialization.jsonObject(with: Data(contentsOf: manifestURL)) as! [String: Any]
    guard manifest["scope"] as? String == reference.scopeKey, manifest["task_id"] as? String == reference.taskId,
          manifest["package_sha256"] as? String == reference.packageSha256,
          let firstPID = manifest["pid"] as? Int, firstPID > 0, firstPID != Int(ProcessInfo.processInfo.processIdentifier),
          let id = manifest["export_id"] as? String, let ledger = try store.load(scopeKey: reference.scopeKey),
          ledger.entries.count == 2, ledger.unconfirmedExports.count == 1,
          ledger.unconfirmedExports[0].id == id, ledger.entries.allSatisfy({ $0.taskId == reference.taskId && $0.packageSha256 == reference.packageSha256 }) else { throw ValidationError("原本机诊断进程、范围或导出意图不匹配") }
    let raw = try Data(contentsOf: stateURL)
    guard manifest["sha256"] as? String == sha(raw) else { throw ValidationError("原本机诊断意图字节已变化") }
    guard try Data(contentsOf: stateURL) == raw else { throw ValidationError("本机诊断验收期间原意图发生变化") }
    try write(["scope": reference.scopeKey, "export_id": id, "task_id": reference.taskId, "package_sha256": reference.packageSha256,
               "first_pid": firstPID, "second_pid": ProcessInfo.processInfo.processIdentifier, "sha256": sha(raw),
               "entries": ledger.entries.count, "unconfirmed": ledger.unconfirmedExports.count,
               "original_bytes_preserved": true], to: directory.appendingPathComponent("result.local.json"))
    print("第二原生进程只读恢复原导出意图，仍为未确认；未补写结果或诊断文件。")
}
