import Foundation
import SparkCore

func notificationRetryChecks() throws {
    let scope = try AlertNotificationScope(controller: node(), identity: "retry-fixture")
    let incident = try noticeIncident("retry", seq: 1)
    func unresolved(_ state: AlertNoticeDelivery) throws -> AlertNotificationLedger {
        var ledger = AlertNotificationLedger(scope: scope); ledger.setEnabled(true)
        try ledger.observe(active: [], checked: [], now: 100)
        try ledger.observe(active: [incident], checked: [], now: 110)
        let id = ledger.pending[0].id; try ledger.beginDelivery(id: id)
        if state == .failed { try ledger.finishDelivery(id: id, accepted: false) }
        return ledger
    }
    let original = try unresolved(.attempting), id = original.notices[0].id
    let review = try original.retryReview(id: id, now: 120)
    expect(review.notice.id == id && review.notice.state == .attempting && review.scope == scope, "再次提示审阅固定原通知、原范围及未确认状态")
    var next = original
    try next.retry(review, incident: incident, now: 121)
    expect(next.pending.count == 1 && next.pending[0].id == id, "用户确认后仅原通知进入待发，不创建替代编号")
    let record = next.retryRecord(id: id)
    expect(record?.count == 1 && record?.lastAt == 121 && record?.priorState == .attempting, "显式重试保留原未确认状态和次数时间")
    rejects("已使用的审阅不能重复创建第二次重试") { try next.retry(review, incident: incident, now: 122) }
    let encoded = try JSONEncoder().encode(next)
    let document = try JSONSerialization.jsonObject(with: encoded) as! [String: Any]
    expect(document["schemaVersion"] as? Int == 2 && document["retryRequests"] != nil, "只有显式重试后写入带审计的v2格式")
    let decoded = try JSONDecoder().decode(AlertNotificationLedger.self, from: encoded)
    try decoded.validate()
    expect(decoded == next, "v2通知重试审计可完整重读")
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("notice-retry-" + UUID().uuidString)
    defer { try? FileManager.default.removeItem(at: directory) }
    let store = try AlertNotificationStore(directory: directory)
    try store.save(original, replacing: nil)
    try store.save(next, replacing: original)
    let persisted = try store.load(scope: scope)
    expect(persisted == next, "同一原文件CAS保存重试记录及待发状态")
    var twice = next
    try twice.beginDelivery(id: id); try twice.finishDelivery(id: id, accepted: false)
    let second = try twice.retryReview(id: id, now: 130)
    try twice.retry(second, incident: incident, now: 131)
    expect(twice.retryRecord(id: id)?.count == 2 && twice.retryRecord(id: id)?.priorState == .failed, "后续失败须重新审阅，次数递增并记录本次原状态")
    rejects("超过120秒的再次提示确认不能使用") { var stale = original; try stale.retry(review, incident: incident, now: 241) }
    rejects("无效当前时间不能放行再次提示") { var invalid = original; try invalid.retry(review, incident: incident, now: .infinity) }
    let unchanged = original
    for blocked in [
        try noticeIncident("other", seq: 2),
        try noticeIncident("retry", seq: 1, version: 2, closed: "recovered"),
        try noticeIncident("retry", seq: 1, version: 2, silenced: true),
        try noticeIncident("retry", seq: 1, version: 2, acknowledged: true)
    ] {
        rejects("错编号、关闭、静默或已确认的原告警不能再次提示触发") { var blockedLedger = original; try blockedLedger.retry(review, incident: blocked, now: 121) }
    }
    expect(original == unchanged, "失败的重试检查不修改原状态")
    var off = original; off.setEnabled(false)
    rejects("关闭本机通知后不能准备再次提示") { _ = try off.retryReview(id: id, now: 120) }
    rejects("关闭或变化后的原记录不能沿用旧确认") { try off.retry(review, incident: incident, now: 121) }
    var sent = original; try sent.finishDelivery(id: id, accepted: true)
    rejects("已受理记录没有默认再次提示入口") { _ = try sent.retryReview(id: id, now: 120) }
    var changed = original
    let newer = try noticeIncident("retry", seq: 1, version: 2)
    try changed.observe(active: [newer], checked: [], now: 115)
    rejects("审阅后持久快照变化需重新审阅") { try changed.retry(review, incident: newer, now: 121) }
    let changedReview = try changed.retryReview(id: id, now: 120)
    rejects("原告警版本回退不能重新提示") { try changed.retry(changedReview, incident: incident, now: 121) }
    var recovery = sent
    let recovered = try noticeIncident("retry", seq: 1, version: 2, closed: "recovered")
    try recovery.observe(active: [], checked: [recovered], now: 121)
    let recoveryID = recovery.pending[0].id
    try recovery.beginDelivery(id: recoveryID); try recovery.finishDelivery(id: recoveryID, accepted: false)
    let failedRecovery = recovery
    let recoveryReview = try recovery.retryReview(id: recoveryID, now: 130)
    try recovery.retry(recoveryReview, incident: recovered, now: 131)
    expect(recovery.pending.first?.kind == .recovered && recovery.pending.first?.id == recoveryID, "恢复通知失败也只重排原恢复，不伪造新触发")
    var oldDocument = try JSONSerialization.jsonObject(with: JSONEncoder().encode(original)) as! [String: Any]
    oldDocument["schemaVersion"] = 1; oldDocument.removeValue(forKey: "retryRequests")
    let oldBytes = try JSONSerialization.data(withJSONObject: oldDocument)
    let old = try JSONDecoder().decode(AlertNotificationLedger.self, from: oldBytes)
    try old.validate()
    let oldEncoded = try JSONSerialization.jsonObject(with: JSONEncoder().encode(old)) as! [String: Any]
    expect(oldEncoded["schemaVersion"] as? Int == 1 && oldEncoded["retryRequests"] == nil, "未重试的v1记录保持原格式，不自动升级或丢失字段")
    var promoted = old
    try promoted.retry(old.retryReview(id: id, now: 120), incident: incident, now: 121)
    expect(promoted.retryRecord(id: id)?.count == 1, "旧v1原意图显式确认后可升级并保留审计")
    var missingAudit = document; missingAudit.removeValue(forKey: "retryRequests")
    rejects("v2缺少重试审计字段不能按空记录加载") {
        let missing = try JSONDecoder().decode(AlertNotificationLedger.self, from: JSONSerialization.data(withJSONObject: missingAudit)); try missing.validate()
    }
    var gaps: [String] = []
    var silentFailure = try unresolved(.failed)
    try silentFailure.observe(active: [noticeIncident("retry", seq: 1, version: 2, silenced: true)], checked: [], now: 115)
    try silentFailure.observe(active: [noticeIncident("retry", seq: 1, version: 3)], checked: [], now: 116)
    if !silentFailure.pending.isEmpty || silentFailure.notices[0].state != .failed { gaps.append("失败记录经静默/解除静默自动重排，绕过显式确认") }
    var restartFailure = try unresolved(.failed)
    restartFailure.setEnabled(false); restartFailure.setEnabled(true)
    try restartFailure.observe(active: [incident], checked: [], now: 119)
    let restartedReview = try restartFailure.retryReview(id: id, now: 120)
    do {
        try restartFailure.retry(restartedReview, incident: incident, now: 121)
        if restartFailure.pending.first?.id != id || restartFailure.retryRecord(id: id)?.count != 1 { gaps.append("重建基线后未重排原失败通知") }
    } catch { gaps.append("重建基线后合法显式重试被拒绝") }
    expect(gaps.isEmpty, "通知失败恢复矩阵：" + gaps.joined(separator: "；"))
    var closedAcrossRestart = failedRecovery
    closedAcrossRestart.setEnabled(false); closedAcrossRestart.setEnabled(true)
    try closedAcrossRestart.observe(active: [], checked: [], now: 140)
    var recoveryRetained = false
    do {
        let retainedReview = try closedAcrossRestart.retryReview(id: recoveryID, now: 141)
        try closedAcrossRestart.retry(retainedReview, incident: recovered, now: 142)
        recoveryRetained = closedAcrossRestart.pending.first?.id == recoveryID
    } catch {}
    expect(recoveryRetained, "关闭再启用后仍保留已关闭恢复通知的原引用，可显式重试失败记录")
}
