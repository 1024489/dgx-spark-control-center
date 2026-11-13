import Foundation
import CryptoKit
import SparkCore

@MainActor
func notificationFixtureChecks(directory: URL, preparing: Bool, probePersistence: Bool = false, preparingRetry: Bool = false, readingV1: Bool = false, resumingRetry: Bool = false) async throws {
    let scope = try AlertNotificationScope(controller: node(), identity: "notification-fixture")
    let preparedURL = directory.appendingPathComponent("prepared.local.json")
    let stateURL = directory.appendingPathComponent("notification-" + scope.key + ".local.json")
    if preparing {
        guard !FileManager.default.fileExists(atPath: directory.path) else { throw ValidationError("通知验收目录已存在，不覆盖") }
    } else {
        guard FileManager.default.fileExists(atPath: preparedURL.path), FileManager.default.fileExists(atPath: stateURL.path) else { throw ValidationError("原验收或通知状态缺失，不创建替代状态") }
    }
    let store = try AlertNotificationStore(directory: directory)
    func digest(_ data: Data) -> String { SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() }
    func write(_ value: [String: Any], to url: URL) throws {
        guard !FileManager.default.fileExists(atPath: url.path) else { throw ValidationError("验收回执已存在，不覆盖") }
        try JSONSerialization.data(withJSONObject: value, options: [.sortedKeys]).write(to: url, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
        let file = try FileHandle(forWritingTo: url); try file.synchronize(); try file.close()
    }
    if preparing {
        var ledger = AlertNotificationLedger(scope: scope); ledger.setEnabled(true)
        try ledger.observe(active: [], checked: [], now: 100)
        try ledger.observe(active: [noticeIncident("original", seq: 1)], checked: [], now: 110)
        try store.save(ledger, replacing: nil)
        let before = ledger, id = ledger.pending[0].id
        try ledger.beginDelivery(id: id); try store.save(ledger, replacing: before)
        if preparingRetry {
            let unresolved = ledger
            let review = try ledger.retryReview(id: id, now: 120)
            try ledger.retry(review, incident: noticeIncident("original", seq: 1), now: 121)
            try store.save(ledger, replacing: unresolved)
            let queued = ledger; try ledger.beginDelivery(id: id)
            try store.save(ledger, replacing: queued)
            guard ledger.retryRecord(id: id)?.count == 1 else { throw ValidationError("原通知再次提示审计未保留") }
        }
        guard try store.load(scope: scope) == ledger, ledger.pending.isEmpty else { throw ValidationError("原发送意图未确认持久") }
        var manifest: [String: Any] = ["scope": scope.key, "notice_id": id, "pid": ProcessInfo.processInfo.processIdentifier,
                                      "sha256": digest(try Data(contentsOf: stateURL)), "system_calls": 0]
        if preparingRetry, let retry = ledger.retryRecord(id: id) {
            manifest["schema_version"] = 2; manifest["retry_count"] = retry.count
            manifest["retry_last_at"] = retry.lastAt; manifest["retry_prior_state"] = retry.priorState.rawValue
        }
        try write(manifest, to: preparedURL)
        print("首原生进程已保存原通知意图后退出；没有调用系统通知。")
        return
    }
    let prepared = try JSONSerialization.jsonObject(with: Data(contentsOf: preparedURL)) as! [String: Any]
    guard prepared["scope"] as? String == scope.key, let firstPID = prepared["pid"] as? Int,
          firstPID > 0, firstPID != Int(ProcessInfo.processInfo.processIdentifier),
          let id = prepared["notice_id"] as? String, let ledger = try store.load(scope: scope), ledger.notices.count == 1,
          ledger.notices[0].id == id, ledger.notices[0].state == .attempting, ledger.pending.isEmpty else { throw ValidationError("原进程、原范围或原通知意图不匹配") }
    let original = try Data(contentsOf: stateURL)
    guard prepared["sha256"] as? String == digest(original) else { throw ValidationError("原通知状态字节已变化") }
    if resumingRetry || prepared["schema_version"] != nil {
        let document = try JSONSerialization.jsonObject(with: original) as! [String: Any]
        guard prepared["schema_version"] as? Int == 2, document["schemaVersion"] as? Int == 2,
              let retry = ledger.retryRecord(id: id), prepared["retry_count"] as? Int == retry.count,
              prepared["retry_last_at"] as? Double == retry.lastAt,
              prepared["retry_prior_state"] as? String == retry.priorState.rawValue else { throw ValidationError("原v2通知审计未按声明次数、时间和原状态恢复") }
    }
    if readingV1 {
        let document = try JSONSerialization.jsonObject(with: original) as! [String: Any]
        guard document["schemaVersion"] as? Int == 1, ledger.retryRecord(id: id) == nil,
              try Data(contentsOf: stateURL) == original else { throw ValidationError("不是原v1意图或读取改动了旧状态") }
        print("旧v1通知原意图只读兼容通过，原ID、未确认状态与字节保持；没有系统通知调用。")
        return
    }
    var wouldSend = false, rejected = false, persistCalls = 0, publishCalls = 0
    let persistProbe: (AlertNotificationLedger, AlertNotificationLedger) async throws -> Void = { _, _ in
        persistCalls += 1
        throw ValidationError("不应再次持久发送")
    }
    do {
        if probePersistence {
            // 刻意模拟派发器误入重发持久步骤，验证验收器不能误报成功。
            try await persistProbe(ledger, ledger)
        } else {
            try await AlertNotificationDispatcher.deliver(id: id, current: ledger, persist: persistProbe,
                                                           publish: { _ in publishCalls += 1 }, send: { _ in wouldSend = true })
        }
    } catch { rejected = true }
    guard rejected, persistCalls == 0, publishCalls == 0, !wouldSend,
          try Data(contentsOf: stateURL) == original else { throw ValidationError("未确认通知进入重发、发布或原状态变化") }
    try write(["scope": scope.key, "notice_id": id, "pid": ProcessInfo.processInfo.processIdentifier, "sha256": digest(original),
               "original_preserved": true, "automatic_send_calls": 0, "persist_calls": persistCalls, "publish_calls": publishCalls,
               "system_calls": 0], to: directory.appendingPathComponent("result.local.json"))
    print("第二原生进程核对原通知意图不变，自动发送被拒绝；没有请求系统权限或发送通知。")
}
