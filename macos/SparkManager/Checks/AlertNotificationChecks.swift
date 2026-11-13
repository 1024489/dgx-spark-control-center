import Foundation
import SparkCore

func noticeIncident(_ id: String, seq: Int, version: Int = 1, closed: String? = nil, silenced: Bool = false, acknowledged: Bool = false) throws -> AlertIncident {
    var rule = alertRuleRaw(), document = alertRuleRaw()["document"]!
    if case var .object(value) = document { value["enabled"] = .bool(true); value["name"] = .string("SECRET_NAME"); value["target"] = .string("SECRET_TARGET"); document = .object(value) }
    rule["id"] = .string("rule_" + id); rule["document"] = document
    var raw = alertIncidentRaw(version: version, rule: rule)
    raw["id"] = .string(id); raw["seq"] = .int(seq); raw["rule_id"] = rule["id"]
    if let closed { raw["resolved_at"] = .int(120); raw["close_reason"] = .string(closed) }
    if silenced { raw["silenced_until"] = .int(105) }
    if acknowledged { raw["acknowledged_by"] = .string("SECRET_ACTOR"); raw["acknowledged_at"] = .int(110) }
    return try AlertIncident(raw: raw)
}

private actor NoticeReadCounter {
    var active = 0
    var peak = 0
    func read(_ id: String) async throws -> AlertIncident {
        active += 1; peak = max(peak, active); defer { active -= 1 }
        try await Task.sleep(nanoseconds: 5_000_000)
        return try noticeIncident(id, seq: 10 + (Int(id.split(separator: "_").last!) ?? 0), version: 2, closed: "recovered")
    }
}

func alertNotificationReaderChecks() async throws {
    let a = try noticeIncident("a", seq: 1), b = try noticeIncident("b", seq: 2), c = try noticeIncident("c", seq: 3)
    let counter = NoticeReadCounter()
    let batch = try await AlertNotificationReader.collect(trackedIDs: ["old_0", "old_1", "old_2", "old_3", "old_4", "old_5", "old_6", "old_7", "old_8", "old_9"], list: { before in
        if before == nil { return AlertIncidentPage(items: [c, b], nextBefore: 2) }
        guard before == 2 else { throw ValidationError("测试游标异常") }
        return AlertIncidentPage(items: [a], nextBefore: nil)
    }, get: { try await counter.read($0) })
    let peak = await counter.peak
    expect(batch.active.count == 3 && batch.checked.count == 10 && peak <= 4 && peak > 1, "通知读完active分页，再以最多四并发核对原编号，不制造无界SSH")
    var wrongIDRejected = false
    do {
        _ = try await AlertNotificationReader.collect(trackedIDs: ["old"], list: { _ in AlertIncidentPage(items: [], nextBefore: nil) },
                                                       get: { _ in try noticeIncident("other", seq: 4, version: 2, closed: "recovered") })
    } catch { wrongIDRejected = true }
    expect(wrongIDRejected, "原编号恢复读取不能接受其他告警")
}

@MainActor
func alertNotificationDispatchChecks() async throws {
    let scope = try AlertNotificationScope(controller: node(), identity: "notice-test")
    var initial = AlertNotificationLedger(scope: scope); initial.setEnabled(true)
    try initial.observe(active: [], checked: [], now: 100)
    try initial.observe(active: [noticeIncident("dispatch", seq: 1)], checked: [], now: 110)
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("notice-dispatch-" + UUID().uuidString)
    defer { try? FileManager.default.removeItem(at: directory) }
    let store = try AlertNotificationStore(directory: directory); try store.save(initial, replacing: nil)
    var memory = initial, sendCalls = 0
    try await AlertNotificationDispatcher.deliver(id: initial.pending[0].id, current: initial, persist: { next, previous in
        try store.save(next, replacing: previous)
    }, publish: { memory = $0 }, send: { _ in
        let durable = try store.load(scope: scope)
        expect(memory.notices[0].state == .attempting && durable == memory, "系统即时前台回调之前，内存与持久意图都已是attempting")
        sendCalls += 1
    })
    let sent = try store.load(scope: scope)
    expect(sendCalls == 1 && sent?.notices[0].state == .sent && memory == sent, "系统受理之后再持久保存发送回执")
    let work = AlertNotificationWork()
    work.start(); let token = try work.token()
    var blocked = initial, wouldSend = false
    do {
        try await AlertNotificationDispatcher.deliver(id: initial.pending[0].id, current: initial, persist: { next, _ in
            blocked = next
            if next.notices[0].state == .attempting { _ = work.stop() }
        }, publish: { _ in }, send: { _ in
            try work.check(token); wouldSend = true
        })
    } catch {}
    expect(!wouldSend && blocked.notices[0].state == .failed, "持久意图后停止生命周期，尚未开始的系统发送被拦截")
    work.start()
    let manualToken = try work.token()
    var release: CheckedContinuation<Void, Never>?
    var entered = false, finished = false
    let manual = Task { @MainActor in
        await work.perform {
            entered = true
            await withCheckedContinuation { release = $0 }
            do { try work.check(manualToken); wouldSend = true } catch {}
            finished = true
        }
    }
    while !entered { await Task.yield() }
    let handle = work.stop()
    expect(handle != nil && !finished, "停止能取得手动工作句柄，不能只等待定时循环")
    release?.resume()
    await handle?.value; _ = await manual.value
    expect(finished && !wouldSend, "等待原手动句柄完成后收尾，停止后的旧代际不能新增系统通知")
}

func alertNotificationChecks() throws {
    let scope = try AlertNotificationScope(controller: node(), identity: "SECRET_IDENTITY")
    var renamed = node(); renamed.label = "另一名称"; renamed.probes = []
    let sameScope = try AlertNotificationScope(controller: renamed, identity: "SECRET_IDENTITY")
    let otherScope = try AlertNotificationScope(controller: node(), identity: "another")
    expect(scope.key == sameScope.key && scope.key != otherScope.key, "通知观察范围绑定认证身份和实际连接，显示名称变化不重建起点")
    let a = try noticeIncident("a", seq: 1), b = try noticeIncident("b", seq: 2)
    var ledger = AlertNotificationLedger(scope: scope)
    expect(!ledger.enabled && ledger.pending.isEmpty, "通知默认关闭")
    try ledger.observe(active: [a], checked: [], now: 110)
    expect(ledger.pending.isEmpty && !ledger.baselineEstablished, "关闭通知时不建立发送状态或补发历史")
    ledger.setEnabled(true)
    try ledger.observe(active: [a], checked: [], now: 110)
    expect(ledger.baselineEstablished && ledger.pending.isEmpty, "首次启用只记录已有告警，不发送历史洪流")
    try ledger.observe(active: [b, a], checked: [], now: 111)
    expect(ledger.pending.count == 1 && ledger.pending[0].kind == .firing, "基线后新出现的持续告警产生一个待发送通知")
    let firing = ledger.pending[0]
    try ledger.observe(active: [b, a], checked: [], now: 112)
    expect(ledger.pending.count == 1, "重复采样和同版本重读不重复排队")
    let beforeDelivery = ledger
    try ledger.beginDelivery(id: firing.id)
    expect(ledger.pending.isEmpty, "发送意图在调用系统前离开可自动重试集合")
    let roundtrip = try JSONDecoder().decode(AlertNotificationLedger.self, from: JSONEncoder().encode(ledger))
    expect(roundtrip.pending.isEmpty && roundtrip.notices.first?.state == .attempting, "发送结果未确认的记录重启后不自动补发")
    try ledger.finishDelivery(id: firing.id, accepted: true)
    let closedB = try noticeIncident("b", seq: 2, version: 2, closed: "recovered")
    try ledger.observe(active: [a], checked: [closedB], now: 121)
    expect(ledger.pending.count == 1 && ledger.pending[0].kind == .recovered, "原告警已发送且服务端明确恢复才提示恢复")
    let snapshot = ledger
    rejects("迟到旧版本不能覆盖已观察状态") { try ledger.observe(active: [b, a], checked: [], now: 122) }
    expect(snapshot == ledger, "无效观察不会部分覆盖通知状态")
    let encoded = String(decoding: try JSONEncoder().encode(ledger), as: UTF8.self)
    expect(!encoded.contains("SECRET") && !encoded.contains(node().host), "本机通知状态只保存范围摘要、固定指标及对象引用，不复制名称地址身份或原文")
    var delayed = AlertNotificationLedger(scope: scope); delayed.setEnabled(true)
    try delayed.observe(active: [], checked: [], now: 100)
    let quiet = try noticeIncident("b", seq: 2, silenced: true)
    try delayed.observe(active: [quiet], checked: [], now: 200)
    expect(delayed.pending.isEmpty, "静默截止即使早于Mac时钟，也须等待服务端真正解除静默")
    let unquiet = try noticeIncident("b", seq: 2, version: 2)
    try delayed.observe(active: [unquiet], checked: [], now: 201)
    expect(delayed.pending.count == 1, "服务端解除静默后，仍活跃且未提示的告警可通知一次")
    let recovered = try noticeIncident("b", seq: 2, version: 3, closed: "recovered")
    try delayed.observe(active: [], checked: [recovered], now: 202)
    expect(delayed.pending.isEmpty, "尚未发出的告警已恢复时抑制过期提示，不制造孤立恢复通知")
    var missing = beforeDelivery
    try missing.observe(active: [], checked: [], now: 113)
    expect(missing.trackedIDs.contains("b") && !missing.pending.contains(where: { $0.kind == .recovered }), "分页中缺失不等于恢复，保留原编号查询")
    var acknowledged = AlertNotificationLedger(scope: scope); acknowledged.setEnabled(true)
    try acknowledged.observe(active: [], checked: [], now: 100)
    try acknowledged.observe(active: [noticeIncident("b", seq: 2, acknowledged: true)], checked: [], now: 111)
    expect(acknowledged.pending.isEmpty, "已确认的新告警不重复通知")
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("alert-notice-" + UUID().uuidString)
    defer { try? FileManager.default.removeItem(at: directory) }
    let store = try AlertNotificationStore(directory: directory)
    try store.save(beforeDelivery, replacing: nil)
    let first = try store.load(scope: scope), second = try store.load(scope: scope)
    expect(first == beforeDelivery && second == first, "通知发送前的状态可跨读取恢复")
    var intent = first!; try intent.beginDelivery(id: firing.id)
    try store.save(intent, replacing: first)
    rejects("第二实例不能覆盖已落盘的原发送意图") { try store.save(second!, replacing: second) }
    let reopened = try AlertNotificationStore(directory: directory).load(scope: scope)
    expect(reopened == intent && reopened?.pending.isEmpty == true, "独立存储重开保留未确认发送，不自动重发")
    let mode = try FileManager.default.attributesOfItem(atPath: store.fileURL(scope: scope).path)[.posixPermissions] as? Int
    expect(mode == 0o600, "通知状态文件私有")
    var off = intent; off.setEnabled(false)
    try store.save(off, replacing: intent)
    let final = try store.load(scope: scope)
    expect(final?.enabled == false && final?.pending.isEmpty == true, "关闭状态持久化且不继续自动发送")
    let finalURL = store.fileURL(scope: scope), original = try Data(contentsOf: finalURL)
    var failures: [String] = []
    for version: Any in [2, "future", NSNull()] {
        var future = try JSONSerialization.jsonObject(with: original) as! [String: Any]
        if version is NSNull { future.removeValue(forKey: "schemaVersion") } else { future["schemaVersion"] = version }
        let futureBytes = try JSONSerialization.data(withJSONObject: future)
        try futureBytes.write(to: finalURL); try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: finalURL.path)
        do { _ = try store.load(scope: scope); failures.append("错误接受版本：" + String(describing: version)) } catch {}
        let futurePreserved = try Data(contentsOf: finalURL)
        expect(futurePreserved == futureBytes, "拒绝未来或缺失版本状态时原文件保持")
    }
    try original.write(to: finalURL)
    var clock = AlertNotificationLedger(scope: scope); clock.setEnabled(true)
    try clock.observe(active: [], checked: [], now: 100)
    try clock.observe(active: [b], checked: [], now: 110)
    let clockID = clock.pending[0].id; try clock.beginDelivery(id: clockID); try clock.finishDelivery(id: clockID, accepted: true)
    var regressed = closedB.raw; regressed["resolved_at"] = .int(30)
    let regressedIncident = try AlertIncident(raw: regressed)
    do {
        try clock.observe(active: [], checked: [regressedIncident], now: 121)
        if clock.pending.first?.kind != .recovered { failures.append("时钟回退后未提示原恢复") }
    } catch { failures.append("错误拒绝服务器时钟回退后的合法恢复") }
    var quietRecovery = AlertNotificationLedger(scope: scope); quietRecovery.setEnabled(true)
    try quietRecovery.observe(active: [], checked: [], now: 100)
    try quietRecovery.observe(active: [b], checked: [], now: 110)
    let quietID = quietRecovery.pending[0].id; try quietRecovery.beginDelivery(id: quietID); try quietRecovery.finishDelivery(id: quietID, accepted: true)
    let quietClosed = try noticeIncident("b", seq: 2, version: 2, closed: "recovered", silenced: true)
    try quietRecovery.observe(active: [], checked: [quietClosed], now: 121)
    if !quietRecovery.pending.isEmpty { failures.append("静默期间错误发送恢复通知") }
    expect(failures.isEmpty, "通知回归矩阵：" + failures.joined(separator: "；"))
    var backlog = AlertNotificationLedger(scope: scope); backlog.setEnabled(true)
    try backlog.observe(active: [], checked: [], now: 100)
    let six = try (1...6).map { try noticeIncident("batch_\($0)", seq: $0) }
    try backlog.observe(active: six, checked: [], now: 110)
    for notice in backlog.pending { try backlog.beginDelivery(id: notice.id); try backlog.finishDelivery(id: notice.id, accepted: true) }
    let closedSix = try (1...6).map { try noticeIncident("batch_\($0)", seq: $0, version: 2, closed: "recovered") }
    try backlog.observe(active: [], checked: closedSix, now: 121)
    expect(backlog.pending.count == 6, "同轮六条恢复先全部进入待发队列")
    for notice in backlog.pending.prefix(5) { try backlog.beginDelivery(id: notice.id); try backlog.finishDelivery(id: notice.id, accepted: true) }
    let nextIDs = Set(backlog.trackedIDs)
    try backlog.observe(active: [], checked: closedSix.filter { nextIDs.contains($0.id) }, now: 122)
    expect(backlog.pending.count == 1 && backlog.pending[0].kind == .recovered, "限流未发出的恢复通知下一轮仍按原编号复核并继续发送")
    func monitor(_ status: String = "ready", at: Double = 100, alive: Bool = true) throws -> AlertMonitorStatus {
        let raw: [String: RPCValue] = ["status": .string(status), "alive": .bool(alive), "at": .number(at), "message": .null]
        return try JSONDecoder().decode(AlertMonitorStatus.self, from: JSONEncoder().encode(raw))
    }
    let ready = try monitor(), degraded = try monitor("degraded"), stopped = try monitor(alive: false), future = try monitor(at: 116)
    expect(AlertNotificationReadiness.isReady(ready, now: 110), "后台已就绪且状态新鲜才允许本机提示")
    expect(!AlertNotificationReadiness.isReady(ready, now: 131) && !AlertNotificationReadiness.isReady(future, now: 110), "后台状态过期或时钟偏差未知时暂停发送")
    expect(!AlertNotificationReadiness.isReady(degraded, now: 110) && !AlertNotificationReadiness.isReady(stopped, now: 110) && !AlertNotificationReadiness.isReady(nil, now: 110), "异常停止或缺少后台证据不能当作正常通知来源")
}
