import Foundation
import CryptoKit
import Darwin

private func noticeHash(_ data: Data) -> String { SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() }
private func noticeIdentifier(_ value: String) -> Bool { value.range(of: "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$", options: .regularExpression) != nil }
private func noticeTime(_ value: Double) -> Bool { value.isFinite && (0...253402300799).contains(value) }
private func noticeEncoder() -> JSONEncoder { let encoder = JSONEncoder(); encoder.outputFormatting = [.sortedKeys]; return encoder }

public struct AlertNotificationBatch {
    public let active: [AlertIncident]
    public let checked: [AlertIncident]
}

public enum AlertNotificationReadiness {
    public static func isReady(_ status: AlertMonitorStatus?, now: Double) -> Bool {
        guard now.isFinite, let status, status.alive, status.status == "ready", let at = status.at, noticeTime(at) else { return false }
        return (-5...30).contains(now - at)
    }
}

@MainActor
public final class AlertNotificationWork {
    private var generation = UUID()
    private var running = false
    private var task: Task<Void, Never>?
    private var taskID = UUID()
    public init() {}
    public func start() { guard !running else { return }; generation = UUID(); running = true }
    public func token() throws -> UUID {
        guard running else { throw ValidationError("本机通知监控已停止") }
        return generation
    }
    public func check(_ token: UUID) throws {
        try Task.checkCancellation()
        guard running, token == generation else { throw ValidationError("原通知工作代际已停止") }
    }
    public func perform(_ operation: @escaping @MainActor () async -> Void) async -> Bool {
        guard running, task == nil else { return false }
        let id = UUID(); taskID = id
        let current = Task { @MainActor in await operation() }
        task = current
        await current.value
        if taskID == id { task = nil }
        return true
    }
    @discardableResult
    public func stop() -> Task<Void, Never>? {
        running = false; generation = UUID()
        task?.cancel()
        return task
    }
}

@MainActor
public enum AlertNotificationDispatcher {
    public static func deliver(id: String, current: AlertNotificationLedger,
                               persist: (AlertNotificationLedger, AlertNotificationLedger) async throws -> Void,
                               publish: (AlertNotificationLedger) -> Void,
                               send: (AlertNotice) async throws -> Void) async throws {
        guard let notice = current.pending.first(where: { $0.id == id }) else { throw ValidationError("原通知已不在待发送队列") }
        var intent = current; try intent.beginDelivery(id: id)
        try await persist(intent, current)
        // 系统可能在add返回前回调前台展示；先发布已经持久的发送意图。
        publish(intent)
        do { try await send(notice) }
        catch {
            var failed = intent; try failed.finishDelivery(id: id, accepted: false)
            try await persist(failed, intent); publish(failed)
            throw error
        }
        var receipt = intent; try receipt.finishDelivery(id: id, accepted: true)
        try await persist(receipt, intent); publish(receipt)
    }
}

public enum AlertNotificationReader {
    public static func collect(trackedIDs: [String], list: @escaping @Sendable (Int?) async throws -> AlertIncidentPage,
                               get: @escaping @Sendable (String) async throws -> AlertIncident) async throws -> AlertNotificationBatch {
        guard trackedIDs.count <= 768, Set(trackedIDs).count == trackedIDs.count, trackedIDs.allSatisfy(noticeIdentifier) else { throw ValidationError("通知原告警查询范围无效") }
        var active: [AlertIncident] = [], before: Int?
        repeat {
            try Task.checkCancellation()
            let page = try await list(before)
            try page.validate(limit: 200, before: before, activeOnly: true)
            active += page.items
            guard active.count <= 256, Set(active.map(\.id)).count == active.count else { throw ValidationError("活跃告警超过规则上限或重复，请重新读取") }
            before = page.nextBefore
        } while before != nil
        let activeIDs = Set(active.map(\.id)), missing = trackedIDs.filter { !activeIDs.contains($0) }
        var checked: [AlertIncident] = []
        for offset in stride(from: 0, to: missing.count, by: 4) {
            try Task.checkCancellation()
            let group = Array(missing[offset..<min(offset + 4, missing.count)])
            let results = try await withThrowingTaskGroup(of: AlertIncident.self) { tasks in
                for id in group {
                    tasks.addTask {
                        let incident = try await get(id)
                        guard incident.id == id else { throw ValidationError("返回告警与原查询编号不一致") }
                        return incident
                    }
                }
                var values: [AlertIncident] = []
                for try await value in tasks { values.append(value) }
                return values
            }
            checked += results
        }
        return AlertNotificationBatch(active: active, checked: checked.sorted { $0.id < $1.id })
    }
}

public struct AlertNotificationScope: Codable, Equatable {
    public let key: String
    public init(controller: NodeConnection, identity: String) throws {
        try controller.validate()
        guard !identity.isEmpty, identity.count <= 200, !identity.unicodeScalars.contains(where: { $0.value < 32 }) else { throw ValidationError("通知认证范围无效") }
        let values = ["id": controller.id, "host": controller.host.lowercased(), "user": controller.user, "alias": controller.sshAlias,
                      "port": String(controller.sshPort), "identity_file": controller.identityFile, "python": controller.python,
                      "ssh_config": controller.sshConfigFile ?? "", "identity": identity]
        key = noticeHash(try noticeEncoder().encode(values))
    }
    fileprivate func validate() throws {
        guard key.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil else { throw ValidationError("通知范围摘要无效") }
    }
}

public enum AlertNoticeKind: String, Codable { case firing, recovered }
public enum AlertNoticeDelivery: String, Codable { case ready, attempting, sent, failed, suppressed }
public struct AlertNotice: Codable, Equatable, Identifiable {
    public let id: String
    public let incidentId: String
    public let kind: AlertNoticeKind
    public let metric: AlertMetric
    public let createdAt: Double
    public fileprivate(set) var state: AlertNoticeDelivery
    public var title: String { kind == .firing ? "Spark出现告警" : "Spark告警已恢复" }
    public var body: String { metric.title + "。请打开管理中心查看原告警和采样状态。" }
}

private struct NoticeObservation: Codable, Equatable {
    let seq: Int
    let ruleId: String
    let ruleRevision: Int
    let openedAt: Double
    var version: Int
    var fingerprint: String
    var baseline: Bool
    var firingSent = false
    var observed = true
    var silenced: Bool
    var acknowledged: Bool
    var closeReason: String?
    var metric: AlertMetric?
    init(_ incident: AlertIncident, baseline: Bool) throws {
        seq = incident.seq; ruleId = incident.rule.id; ruleRevision = incident.rule.revision; openedAt = incident.openedAt
        version = incident.version; fingerprint = noticeHash(try noticeEncoder().encode(incident.raw)); self.baseline = baseline
        silenced = incident.silencedUntil != nil; acknowledged = incident.acknowledgedBy != nil; closeReason = incident.closeReason; metric = incident.rule.metric
    }
    func matches(_ incident: AlertIncident) -> Bool {
        seq == incident.seq && ruleId == incident.rule.id && ruleRevision == incident.rule.revision && openedAt == incident.openedAt
    }
}

public struct AlertNoticeRetryReview: Identifiable, Equatable {
    public var id: String { notice.id }
    public let notice: AlertNotice
    public let scope: AlertNotificationScope
    public let reviewedAt: Double
    fileprivate let ledgerSHA256: String
    fileprivate init(notice: AlertNotice, scope: AlertNotificationScope, reviewedAt: Double, ledgerSHA256: String) {
        self.notice = notice; self.scope = scope; self.reviewedAt = reviewedAt; self.ledgerSHA256 = ledgerSHA256
    }
}

public struct AlertNoticeRetryRecord: Codable, Equatable {
    public let count: Int
    public let lastAt: Double
    public let priorState: AlertNoticeDelivery
}

public struct AlertNotificationLedger: Codable, Equatable {
    private var schemaVersion = 1
    public let scope: AlertNotificationScope
    public private(set) var enabled = false
    public private(set) var baselineEstablished = false
    public private(set) var notices: [AlertNotice] = []
    private var known: [String: NoticeObservation] = [:]
    private var highWatermark = 0
    private var retryRequests: [String: AlertNoticeRetryRecord] = [:]
    private enum CodingKeys: String, CodingKey, CaseIterable {
        case schemaVersion, scope, enabled, baselineEstablished, notices, known, highWatermark, retryRequests
    }
    private struct FieldKey: CodingKey {
        let stringValue: String
        let intValue: Int? = nil
        init?(stringValue: String) { self.stringValue = stringValue }
        init?(intValue: Int) { return nil }
    }
    public init(scope: AlertNotificationScope) { self.scope = scope }
    public init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        let version = try values.decode(Int.self, forKey: .schemaVersion)
        let keys = Set(try decoder.container(keyedBy: FieldKey.self).allKeys.map(\.stringValue))
        let required = Set(CodingKeys.allCases.filter { version == 2 || $0 != .retryRequests }.map(\.rawValue))
        guard [1, 2].contains(version), keys == required else { throw ValidationError("通知持久格式版本或字段不支持，未覆盖原记录") }
        schemaVersion = version
        scope = try values.decode(AlertNotificationScope.self, forKey: .scope)
        enabled = try values.decode(Bool.self, forKey: .enabled)
        baselineEstablished = try values.decode(Bool.self, forKey: .baselineEstablished)
        notices = try values.decode([AlertNotice].self, forKey: .notices)
        known = try values.decode([String: NoticeObservation].self, forKey: .known)
        highWatermark = try values.decode(Int.self, forKey: .highWatermark)
        retryRequests = version == 2 ? try values.decode([String: AlertNoticeRetryRecord].self, forKey: .retryRequests) : [:]
        try validate()
    }
    public func encode(to encoder: Encoder) throws {
        var values = encoder.container(keyedBy: CodingKeys.self)
        try values.encode(schemaVersion, forKey: .schemaVersion); try values.encode(scope, forKey: .scope)
        try values.encode(enabled, forKey: .enabled); try values.encode(baselineEstablished, forKey: .baselineEstablished)
        try values.encode(notices, forKey: .notices); try values.encode(known, forKey: .known)
        try values.encode(highWatermark, forKey: .highWatermark)
        if schemaVersion == 2 { try values.encode(retryRequests, forKey: .retryRequests) }
    }
    public var retryCandidates: [AlertNotice] { notices.filter { [.attempting, .failed].contains($0.state) } }
    public func retryRecord(id: String) -> AlertNoticeRetryRecord? { retryRequests[id] }
    public func retryReview(id: String, now: Double) throws -> AlertNoticeRetryReview {
        try validate()
        guard enabled, baselineEstablished, noticeTime(now), let notice = retryCandidates.first(where: { $0.id == id }), known[notice.incidentId] != nil else { throw ValidationError("原通知未载入、已受理或本机通知未启用，不能准备再次提示") }
        return AlertNoticeRetryReview(notice: notice, scope: scope, reviewedAt: now, ledgerSHA256: noticeHash(try noticeEncoder().encode(self)))
    }
    public mutating func retry(_ review: AlertNoticeRetryReview, incident: AlertIncident, now: Double) throws {
        try validate()
        guard enabled, baselineEstablished, review.scope == scope, noticeTime(now), noticeTime(review.reviewedAt),
              (0...120).contains(now - review.reviewedAt), review.ledgerSHA256 == noticeHash(try noticeEncoder().encode(self)),
              retryCandidates.contains(review.notice), incident.id == review.notice.incidentId, incident.rule.metric == review.notice.metric else { throw ValidationError("再次提示的原范围、记录或确认已变化/过期，请重新审阅") }
        var next = self
        try next.apply(active: [], checked: [incident], now: now)
        guard let index = next.notices.firstIndex(where: { $0.id == review.id }), [.failed, .attempting].contains(next.notices[index].state) else { throw ValidationError("原告警当前已关闭、已确认或静默，未再次提示") }
        if review.notice.kind == .firing { next.known[incident.id]?.baseline = false }
        next.notices[index].state = .ready
        guard next.pending.contains(where: { $0.id == review.id }) else { throw ValidationError("原告警当前不满足再次提示条件") }
        let count = next.retryRequests[review.id]?.count ?? 0
        guard count < Int(Int32.max) else { throw ValidationError("原通知重试次数超出支持范围") }
        next.schemaVersion = 2
        next.retryRequests[review.id] = AlertNoticeRetryRecord(count: count + 1, lastAt: now, priorState: review.notice.state)
        try next.validate()
        self = next
    }
    public var trackedIDs: [String] {
        let recovering = notices.filter { $0.kind == .recovered && $0.state == .ready }.map(\.incidentId)
        return Set(known.filter { $0.value.closeReason == nil }.keys).union(recovering).sorted()
    }
    public var pending: [AlertNotice] {
        guard enabled, baselineEstablished else { return [] }
        return notices.filter { notice in
            guard notice.state == .ready, let record = known[notice.incidentId], record.observed else { return false }
            if notice.kind == .recovered { return record.closeReason == "recovered" && record.firingSent && !record.silenced }
            return record.closeReason == nil && !record.baseline && !record.firingSent && !record.silenced && !record.acknowledged
        }
    }
    public mutating func setEnabled(_ enabled: Bool) {
        guard self.enabled != enabled else { return }
        self.enabled = enabled; baselineEstablished = false
        for index in notices.indices where notices[index].state == .ready { notices[index].state = .suppressed }
    }
    public mutating func observe(active: [AlertIncident], checked: [AlertIncident], now: Double) throws {
        guard enabled else { return }
        var next = self
        try next.apply(active: active, checked: checked, now: now)
        try next.validate()
        self = next
    }
    private mutating func apply(active: [AlertIncident], checked: [AlertIncident], now: Double) throws {
        guard noticeTime(now), active.count <= 256, checked.count <= 512,
              Set(active.map(\.id)).count == active.count, Set(active.map(\.seq)).count == active.count,
              Set(active.map { $0.rule.id }).count == active.count,
              active.allSatisfy({ $0.resolvedAt == nil && $0.closeReason == nil }),
              Set((active + checked).map(\.id)).count == active.count + checked.count,
              checked.allSatisfy({ known[$0.id] != nil }) else { throw ValidationError("通知观察范围、重复记录或原编号核对无效") }
        for incident in active + checked {
            try incident.rule.validateEditable()
            guard Set(incident.raw.keys) == ["seq", "id", "rule_id", "rule_revision", "opened_at", "resolved_at", "close_reason", "version", "acknowledged_by", "acknowledged_at", "silenced_until", "rule"],
                  noticeTime(incident.openedAt), incident.resolvedAt.map(noticeTime) ?? true,
                  (incident.resolvedAt == nil) == (incident.closeReason == nil) else { throw ValidationError("告警包含不支持字段或时间状态无效，未生成通知") }
        }
        if !baselineEstablished {
            let retryIDs = Set(retryCandidates.map(\.incidentId))
            var baseline = known.filter { retryIDs.contains($0.key) }
            for id in baseline.keys { baseline[id]?.observed = false }
            for incident in active {
                var current = try NoticeObservation(incident, baseline: true)
                if let previous = baseline[incident.id] {
                    guard previous.matches(incident), incident.version >= previous.version,
                          incident.version != previous.version || current.fingerprint == previous.fingerprint,
                          previous.closeReason == nil || current.closeReason == previous.closeReason else { throw ValidationError("原告警身份、版本或关闭状态回退，请重新核对来源") }
                    current.firingSent = previous.firingSent
                }
                baseline[incident.id] = current
            }
            known = baseline
            highWatermark = known.values.map(\.seq).max() ?? 0; baselineEstablished = true
            return
        }
        for id in known.keys { known[id]?.observed = false }
        for incident in active + checked {
            var current = try NoticeObservation(incident, baseline: false)
            if let previous = known[incident.id] {
                guard previous.matches(incident), incident.version >= previous.version,
                      incident.version != previous.version || current.fingerprint == previous.fingerprint,
                      previous.closeReason == nil || current.closeReason == previous.closeReason else { throw ValidationError("原告警身份、版本或关闭状态回退，请重新核对来源") }
                current.baseline = previous.baseline; current.firingSent = previous.firingSent
            } else {
                guard incident.seq > highWatermark else { throw ValidationError("告警来源序号回退，请重新建立通知观察起点") }
            }
            known[incident.id] = current
            let eligible = current.closeReason == nil && !current.baseline && !current.firingSent && !current.silenced && !current.acknowledged && incident.rule.isEnabled
            if !eligible {
                for index in notices.indices where notices[index].incidentId == incident.id && notices[index].kind == .firing && notices[index].state == .ready { notices[index].state = .suppressed }
            }
            if eligible, let metric = current.metric { enqueue(incident.id, kind: .firing, metric: metric, now: now) }
            if current.closeReason == "recovered", current.firingSent, !current.silenced, let metric = current.metric { enqueue(incident.id, kind: .recovered, metric: metric, now: now) }
        }
        highWatermark = max(highWatermark, (active + checked).map(\.seq).max() ?? 0)
        // 已完成的旧记录有界保留，未确认发送和失败记录不静默丢弃。
        let completed = notices.filter { [.sent, .suppressed].contains($0.state) }.suffix(256).map(\.id)
        notices.removeAll { [.sent, .suppressed].contains($0.state) && !completed.contains($0.id) }
        let noticeIDs = Set(notices.map(\.id))
        retryRequests = retryRequests.filter { noticeIDs.contains($0.key) }
        let retained = Set(notices.filter { [.ready, .attempting, .failed].contains($0.state) }.map(\.incidentId))
        let closed = known.filter { $0.value.closeReason != nil && !retained.contains($0.key) }.sorted { $0.value.seq > $1.value.seq }
        for entry in closed.dropFirst(256) { known.removeValue(forKey: entry.key) }
    }
    private mutating func enqueue(_ incident: String, kind: AlertNoticeKind, metric: AlertMetric, now: Double) {
        let id = noticeHash(Data((scope.key + ":" + incident + ":" + kind.rawValue).utf8))
        if let index = notices.firstIndex(where: { $0.id == id }) {
            if notices[index].state == .suppressed && kind == .firing { notices[index].state = .ready }
            return
        }
        notices.append(AlertNotice(id: id, incidentId: incident, kind: kind, metric: metric, createdAt: now, state: .ready))
    }
    public mutating func beginDelivery(id: String) throws {
        guard pending.contains(where: { $0.id == id }), let index = notices.firstIndex(where: { $0.id == id }) else { throw ValidationError("通知状态已变化，不能重复发送") }
        notices[index].state = .attempting
    }
    public mutating func finishDelivery(id: String, accepted: Bool) throws {
        guard let index = notices.firstIndex(where: { $0.id == id }), notices[index].state == .attempting else { throw ValidationError("通知缺少原发送意图") }
        notices[index].state = accepted ? .sent : .failed
        if accepted && notices[index].kind == .firing { known[notices[index].incidentId]?.firingSent = true }
    }
    public func validate() throws {
        try scope.validate()
        let noticeIDs = Set(notices.map(\.id))
        guard [1, 2].contains(schemaVersion), schemaVersion != 1 || retryRequests.isEmpty,
              Set(retryRequests.keys).isSubset(of: noticeIDs),
              retryRequests.values.allSatisfy({ (1...Int(Int32.max)).contains($0.count) && noticeTime($0.lastAt) && [.failed, .attempting].contains($0.priorState) }),
              highWatermark >= 0, known.count <= 768, notices.count <= 1024,
              Set(notices.map(\.id)).count == notices.count, Set(known.values.map(\.seq)).count == known.count,
              known.allSatisfy({ noticeIdentifier($0.key) && noticeIdentifier($0.value.ruleId) && $0.value.seq > 0 && $0.value.seq <= highWatermark && $0.value.ruleRevision > 0 && $0.value.version > 0 && noticeTime($0.value.openedAt) }),
              notices.allSatisfy({ $0.id == noticeHash(Data((scope.key + ":" + $0.incidentId + ":" + $0.kind.rawValue).utf8)) && noticeIdentifier($0.incidentId) && noticeTime($0.createdAt) }) else { throw ValidationError("通知持久状态无效或超过支持上限，请先核对未确认记录") }
    }
}

public struct AlertNotificationStore {
    public let directory: URL
    public init(directory: URL) throws {
        self.directory = directory
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        try withLock {}
    }
    public func fileURL(scope: AlertNotificationScope) -> URL { directory.appendingPathComponent("notification-" + scope.key + ".local.json") }
    private func withLock<T>(_ action: () throws -> T) throws -> T {
        var info = stat()
        guard lstat(directory.path, &info) == 0, info.st_mode & mode_t(S_IFMT) == mode_t(S_IFDIR), info.st_uid == geteuid(), info.st_mode & 0o077 == 0 else { throw ValidationError("通知状态目录须私有且属于当前用户") }
        let fd = open(directory.appendingPathComponent("notifications.lock").path, O_CREAT | O_RDWR | O_NOFOLLOW, 0o600)
        guard fd >= 0 else { throw ValidationError("通知状态锁无法打开") }
        defer { close(fd) }
        guard fstat(fd, &info) == 0, info.st_mode & mode_t(S_IFMT) == mode_t(S_IFREG), info.st_uid == geteuid(), info.st_mode & 0o077 == 0, info.st_nlink == 1,
              flock(fd, LOCK_EX | LOCK_NB) == 0 else { throw ValidationError("通知状态正由另一实例处理或锁身份无效") }
        return try action()
    }
    private func read(_ scope: AlertNotificationScope) throws -> AlertNotificationLedger? {
        try scope.validate()
        let path = fileURL(scope: scope).path; var info = stat()
        if lstat(path, &info) != 0 { if errno == ENOENT { return nil }; throw ValidationError("通知状态无法读取") }
        guard info.st_mode & mode_t(S_IFMT) == mode_t(S_IFREG), info.st_uid == geteuid(), info.st_mode & 0o077 == 0, info.st_nlink == 1, info.st_size <= 1024*1024 else { throw ValidationError("通知状态文件身份或大小无效") }
        let fd = open(path, O_RDONLY | O_NOFOLLOW)
        guard fd >= 0 else { throw ValidationError("通知状态无法打开") }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true); defer { try? handle.close() }
        let data = try handle.readToEnd() ?? Data()
        guard data.count <= 1024*1024 else { throw ValidationError("通知状态超过支持大小") }
        let ledger = try JSONDecoder().decode(AlertNotificationLedger.self, from: data)
        try ledger.validate()
        guard ledger.scope == scope else { throw ValidationError("通知状态不属于当前原连接及身份") }
        return ledger
    }
    public func load(scope: AlertNotificationScope) throws -> AlertNotificationLedger? { try withLock { try read(scope) } }
    public func save(_ ledger: AlertNotificationLedger, replacing expected: AlertNotificationLedger?) throws {
        try ledger.validate()
        let data = try noticeEncoder().encode(ledger)
        guard data.count <= 1024*1024 else { throw ValidationError("通知状态超过支持大小") }
        try withLock {
            guard try read(ledger.scope) == expected else { throw ValidationError("通知状态已由另一实例更新，请重新读取") }
            let temporary = directory.appendingPathComponent("notification-" + UUID().uuidString + ".tmp")
            defer { try? FileManager.default.removeItem(at: temporary) }
            let fd = open(temporary.path, O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW, 0o600)
            guard fd >= 0 else { throw ValidationError("通知状态临时文件无法创建") }
            let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
            do { try handle.write(contentsOf: data); try handle.synchronize(); try handle.close() }
            catch { try? handle.close(); throw error }
            guard rename(temporary.path, fileURL(scope: ledger.scope).path) == 0 else { throw ValidationError("通知状态未能替换原文件") }
            let directoryFD = open(directory.path, O_RDONLY)
            guard directoryFD >= 0 else { throw ValidationError("通知状态目录无法同步") }
            defer { close(directoryFD) }
            guard fsync(directoryFD) == 0, try read(ledger.scope) == ledger else { throw ValidationError("通知状态写后持久核对未通过") }
        }
    }
}
