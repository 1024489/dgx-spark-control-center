import Foundation

public enum AlertMetric: String, Codable, CaseIterable, Identifiable {
    case nodeUnreachable = "node_unreachable", serviceUnready = "service_unready", memoryPercent = "memory_percent"
    case diskFreeGib = "disk_free_gib", temperatureC = "temperature_c", queueWaiting = "queue_waiting", collectorError = "collector_error"
    public var id: String { rawValue }
    public var title: String {
        switch self {
        case .nodeUnreachable: return "节点失联"
        case .serviceUnready: return "服务未就绪（要求运行）"
        case .memoryPercent: return "统一内存使用"
        case .diskFreeGib: return "磁盘剩余"
        case .temperatureC: return "GPU温度"
        case .queueWaiting: return "主节点队列等待"
        case .collectorError: return "采集异常"
        }
    }
    public var unit: String { switch self { case .memoryPercent: return "%"; case .diskFreeGib: return "GiB"; case .temperatureC: return "°C"; case .queueWaiting: return "个"; default: return "异常1／正常0" } }
    public var targetsService: Bool { self == .serviceUnready || self == .queueWaiting }
    public var requiresSpark: Bool { [.memoryPercent, .diskFreeGib, .temperatureC].contains(self) }
    public var isBoolean: Bool { [.nodeUnreachable, .serviceUnready, .collectorError].contains(self) }
}

private func alertObject(_ value: RPCValue?) throws -> [String: RPCValue] {
    guard case let .object(value) = value else { throw ValidationError("告警对象字段缺失或无效") }; return value
}
private func alertText(_ value: RPCValue?, id: Bool = false, maximum: Int = 200) throws -> String {
    guard case let .string(text) = value, !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
          text.unicodeScalars.count <= maximum, !text.unicodeScalars.contains(where: { $0.value < 32 }),
          !id || text.range(of: "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$", options: .regularExpression) != nil else { throw ValidationError("告警文本或身份无效") }
    return text
}
private func alertInteger(_ value: RPCValue?, minimum: Int = 1, maximum: Int = Int(Int32.max)) throws -> Int {
    guard case let .int(number) = value, (minimum...maximum).contains(number) else { throw ValidationError("告警修订、版本或持续时间无效") }; return number
}
private func alertNumber(_ value: RPCValue?) throws -> Double {
    let number: Double
    switch value {
    case .int(let value):
        guard let exact = Double(exactly: value) else { throw ValidationError("阈值整数超出表单精度，不能静默取整") }; number = exact
    case .number(let value): number = value
    default: throw ValidationError("告警阈值须为数值")
    }
    guard number.isFinite, (0...9_007_199_254_740_992).contains(number) else { throw ValidationError("阈值超出当前表单可精确表达的范围") }; return number
}
private func alertOptionalTime(_ raw: [String: RPCValue], _ key: String) throws -> Double? {
    if raw[key] == .null { return nil }
    return try alertNumber(raw[key])
}
private func alertOptionalText(_ raw: [String: RPCValue], _ key: String) throws -> String? {
    if raw[key] == .null { return nil }; return try alertText(raw[key])
}
private let alertDocumentFields: Set<String> = ["name", "metric", "target", "threshold", "clear_threshold", "for_seconds", "recover_seconds", "enabled"]

public struct AlertRule: Decodable, Equatable, Identifiable {
    public let raw: [String: RPCValue]
    public let id: String
    public let revision: Int
    public let catalogRevision: Int
    public let document: [String: RPCValue]
    public let name: String
    public var metric: AlertMetric? { if case let .string(value)? = document["metric"] { return AlertMetric(rawValue: value) }; return nil }
    public var isEnabled: Bool { document["enabled"] == .bool(true) }
    public init(raw: [String: RPCValue]) throws {
        self.raw = raw; id = try alertText(raw["id"], id: true); revision = try alertInteger(raw["revision"])
        catalogRevision = try alertInteger(raw["catalog_revision"]); document = try alertObject(raw["document"])
        guard case .bool = document["enabled"] else { throw ValidationError("告警启用状态未知，不能当作已停用") }
        name = try alertText(document["name"], maximum: 80)
    }
    public init(from decoder: Decoder) throws { try self.init(raw: alertObject(RPCValue(from: decoder))) }
    public func validateEditable() throws {
        guard Set(raw.keys) == ["id", "revision", "catalog_revision", "document"] else { throw ValidationError("规则包含未来字段，当前应用不能覆盖编辑") }
        try checkAlertPayload(.alertRuleSave, ["rule_id": .string(id), "expected_revision": .int(revision), "catalog_revision": .int(catalogRevision), "document": .object(document)])
    }
}

public struct AlertRuleDraft: Equatable {
    public let ruleId: String
    public let expectedRevision: Int
    public let catalogRevision: Int
    public var name = ""
    public var metric = AlertMetric.memoryPercent
    public var target = ""
    public var threshold = 90.0
    public var clearThreshold = 80.0
    public var forSeconds = 60
    public var recoverSeconds = 30
    public var isEnabled = false
    public init(catalog: ServiceCatalog, ruleId: String = UUID().uuidString) throws {
        guard let revision = catalog.registryRevision, revision > 0 else { throw ValidationError("请先读取有效登记目录") }
        self.ruleId = ruleId; expectedRevision = 0; catalogRevision = revision
    }
    public init(rule: AlertRule, catalog: ServiceCatalog) throws {
        try rule.validateEditable()
        guard let revision = catalog.registryRevision, revision > 0, let metric = rule.metric else { throw ValidationError("规则指标或目录当前不支持编辑") }
        ruleId = rule.id; expectedRevision = rule.revision; catalogRevision = revision
        name = rule.name; self.metric = metric; target = try alertText(rule.document["target"], id: true)
        threshold = try alertNumber(rule.document["threshold"]); clearThreshold = try alertNumber(rule.document["clear_threshold"])
        forSeconds = try alertInteger(rule.document["for_seconds"], minimum: 0, maximum: 86400)
        recoverSeconds = try alertInteger(rule.document["recover_seconds"], minimum: 0, maximum: 86400); isEnabled = rule.isEnabled
    }
    public static func parseThreshold(_ text: String) throws -> Double { try RegistryDraft.parseBudget(text) }
    public func checkedParameters(catalog: ServiceCatalog, replacing original: AlertRule?) throws -> [String: RPCValue] {
        let payload = try parameters(catalog: catalog)
        if let original {
            guard original.id == ruleId, original.revision == expectedRevision else { throw ValidationError("原规则身份或修订已变化") }
            guard original.document != (try alertObject(payload["document"])) || original.catalogRevision != catalogRevision else { throw ValidationError("配置及目录绑定均未变化，无需保存新修订") }
        } else { guard expectedRevision == 0 else { throw ValidationError("编辑规则缺少原配置") } }
        return payload
    }
    public func parameters(catalog: ServiceCatalog) throws -> [String: RPCValue] {
        guard catalog.registryRevision == catalogRevision else { throw ValidationError("登记目录已变化，请重新核对规则") }
        if metric.targetsService { guard catalog.services[target] != nil else { throw ValidationError("请选择已登记的服务") } }
        else { guard let node = catalog.nodes[target], !metric.requiresSpark || node.role == "spark" else { throw ValidationError("请选择支持该指标的已登记节点") } }
        func numeric(_ value: Double) -> RPCValue { if let number = Int(exactly: value) { return .int(number) }; return .number(value) }
        let payload: [String: RPCValue] = ["rule_id": .string(ruleId), "expected_revision": .int(expectedRevision), "catalog_revision": .int(catalogRevision), "document": .object([
            "name": .string(name), "metric": .string(metric.rawValue), "target": .string(target), "threshold": numeric(threshold), "clear_threshold": numeric(clearThreshold),
            "for_seconds": .int(forSeconds), "recover_seconds": .int(recoverSeconds), "enabled": .bool(isEnabled)])]
        try checkAlertPayload(.alertRuleSave, payload); return payload
    }
}

public func checkAlertPayload(_ action: ManagedOperation, _ payload: [String: RPCValue]) throws {
    if action == .alertRuleSave {
        guard Set(payload.keys) == ["rule_id", "expected_revision", "catalog_revision", "document"] else { throw ValidationError("规则请求字段缺失或不支持") }
        _ = try alertText(payload["rule_id"], id: true); _ = try alertInteger(payload["expected_revision"], minimum: 0, maximum: Int(Int32.max)-1)
        _ = try alertInteger(payload["catalog_revision"], maximum: Int(Int32.max)-1)
        let document = try alertObject(payload["document"])
        guard Set(document.keys) == alertDocumentFields, case .bool = document["enabled"],
              let metric = AlertMetric(rawValue: try alertText(document["metric"])) else { throw ValidationError("规则包含当前不支持的指标或字段") }
        _ = try alertText(document["name"], maximum: 80); _ = try alertText(document["target"], id: true)
        let threshold = try alertNumber(document["threshold"]), clear = try alertNumber(document["clear_threshold"])
        _ = try alertInteger(document["for_seconds"], minimum: 0, maximum: 86400); _ = try alertInteger(document["recover_seconds"], minimum: 0, maximum: 86400)
        if metric.isBoolean { guard threshold == 1, clear == 0 else { throw ValidationError("状态规则阈值固定为异常1和正常0") } }
        else if metric == .diskFreeGib { guard clear > threshold else { throw ValidationError("磁盘恢复阈值须高于触发阈值") } }
        else { guard clear < threshold, metric != .memoryPercent || threshold <= 100, metric != .temperatureC || threshold <= 150 else { throw ValidationError("告警触发和恢复阈值无效") } }
    } else {
        guard action == .alertAcknowledge || action == .alertSilence,
              Set(payload.keys) == (action == .alertSilence ? ["incident_id", "expected_version", "seconds"] : ["incident_id", "expected_version"]) else { throw ValidationError("告警管理动作或字段不支持") }
        _ = try alertText(payload["incident_id"], id: true); _ = try alertInteger(payload["expected_version"], maximum: Int(Int32.max)-1)
        if action == .alertSilence { _ = try alertInteger(payload["seconds"], minimum: 0, maximum: 86400) }
    }
}

public struct AlertIncident: Decodable, Equatable, Identifiable {
    public let raw: [String: RPCValue]
    public let id: String
    public let seq: Int
    public let version: Int
    public let rule: AlertRule
    public let openedAt: Double
    public let resolvedAt: Double?
    public let closeReason: String?
    public let acknowledgedBy: String?
    public let acknowledgedAt: Double?
    public let silencedUntil: Double?
    public init(raw: [String: RPCValue]) throws {
        self.raw = raw; id = try alertText(raw["id"], id: true); seq = try alertInteger(raw["seq"], maximum: Int.max)
        version = try alertInteger(raw["version"]); rule = try AlertRule(raw: alertObject(raw["rule"]))
        guard raw["rule_id"] == .string(rule.id), raw["rule_revision"] == .int(rule.revision) else { throw ValidationError("告警事件与原规则修订不一致") }
        openedAt = try alertNumber(raw["opened_at"]); resolvedAt = try alertOptionalTime(raw, "resolved_at"); closeReason = try alertOptionalText(raw, "close_reason")
        acknowledgedBy = try alertOptionalText(raw, "acknowledged_by"); acknowledgedAt = try alertOptionalTime(raw, "acknowledged_at"); silencedUntil = try alertOptionalTime(raw, "silenced_until")
    }
    public init(from decoder: Decoder) throws { try self.init(raw: alertObject(RPCValue(from: decoder))) }
    public func parameters(action: ManagedOperation, seconds: Int = 0) throws -> [String: RPCValue] {
        guard Set(raw.keys) == ["seq", "id", "rule_id", "rule_revision", "opened_at", "resolved_at", "close_reason", "version", "acknowledged_by", "acknowledged_at", "silenced_until", "rule"], resolvedAt == nil else { throw ValidationError("告警已关闭或包含不支持的字段，请重新读取") }
        var payload: [String: RPCValue] = ["incident_id": .string(id), "expected_version": .int(version)]
        if action == .alertSilence { payload["seconds"] = .int(seconds) }
        try checkAlertPayload(action, payload); return payload
    }
}

public struct AlertIncidentPage: Decodable {
    public let items: [AlertIncident]
    public let nextBefore: Int?
    public init(items: [AlertIncident], nextBefore: Int?) { self.items = items; self.nextBefore = nextBefore }
    public func validate(limit: Int, before: Int?, activeOnly: Bool) throws {
        guard (1...200).contains(limit), items.count <= limit, Set(items.map(\.id)).count == items.count,
              zip(items, items.dropFirst()).allSatisfy({ $0.seq > $1.seq }), items.allSatisfy({ (before == nil || $0.seq < before!) && (!activeOnly || $0.resolvedAt == nil) }),
              nextBefore == nil || (!items.isEmpty && nextBefore == items.last?.seq) else { throw ValidationError("告警分页顺序、筛选或游标不一致") }
    }
}

public struct AlertState: Decodable, Identifiable {
    public let ruleId: String
    public var id: String { ruleId }
    public let status: String
    public let value: Double?
    public let reason: String
    public let lastAt: Double?
}
public struct AlertEvent: Decodable, Identifiable {
    public let seq: Int
    public var id: Int { seq }
    public let ruleId: String
    public let incidentId: String?
    public let kind: String
    public let at: Double
    public let actor: String?
    public let payload: [String: RPCValue]
}
public struct AlertEventPage: Decodable {
    public let items: [AlertEvent]
    public let nextAfter: Int
    public func validate(after: Int, incidentId: String, limit: Int = 100) throws {
        guard after >= 0, (1...200).contains(limit), items.count <= limit, items.allSatisfy({ $0.seq > after && $0.incidentId == incidentId && $0.at.isFinite && $0.at >= 0 }),
              zip(items, items.dropFirst()).allSatisfy({ $0.seq < $1.seq }), nextAfter == (items.last?.seq ?? after) else { throw ValidationError("告警事件与原对象、顺序或游标不一致") }
    }
}
public struct AlertMonitorStatus: Decodable {
    public let status: String
    public let alive: Bool
    public let at: Double?
    public let message: String?
}

extension ControllerCapabilities {
    public func allowsAlertOperation(_ action: ManagedOperation) -> Bool {
        alerts == true && action.isAlertOperation && alertTaskActions?.contains(action.rawValue) == true && (role == "admin" || role == "operator" && action != .alertRuleSave)
    }
}

extension OperationSubmission {
    public func validateAlertRules(_ rules: [AlertRule], catalogRevision: Int?) throws {
        guard action == .alertRuleSave, rules.count <= 256, Set(rules.map(\.id)).count == rules.count else { throw ValidationError("当前规则目录无效") }
        try checkAlertPayload(action, payload); try validateCatalogRevision(catalogRevision)
        guard case let .string(id)? = payload["rule_id"], case let .int(expected)? = payload["expected_revision"] else { throw ValidationError("缺少原规则身份及修订") }
        if expected == 0 { guard !rules.contains(where: { $0.id == id }), rules.count < 256 else { throw ValidationError("规则已存在或数量达上限，请重新读取") } }
        else {
            guard let current = rules.first(where: { $0.id == id }), current.revision == expected else { throw ValidationError("告警规则已变化，请重新读取原修订") }
            try current.validateEditable()
        }
    }
    public func validateAlertIncident(_ incident: AlertIncident) throws {
        guard action == .alertAcknowledge || action == .alertSilence else { throw ValidationError("原请求不是告警管理动作") }
        let seconds: Int
        if action == .alertSilence { seconds = try alertInteger(payload["seconds"], minimum: 0, maximum: 86400) } else { seconds = 0 }
        guard try incident.parameters(action: action, seconds: seconds) == payload else { throw ValidationError("原告警事件版本或状态已变化，请重新读取") }
    }
}

public struct AlertOperationOutcome {
    public let operation: ManagedOperation
    public let rule: AlertRule?
    public let incident: AlertIncident?
    public init(task: ManagedTask, checkpoints: [String: RPCValue]) throws {
        guard let action = ManagedOperation(rawValue: task.action), action.isAlertOperation, task.status == "succeeded" else { throw ValidationError("告警任务没有明确成功状态") }
        try checkAlertPayload(action, task.payload)
        let report = try alertObject(checkpoints["alert"])
        guard Set(report.keys) == ["operation", "before", "after"], report["operation"] == .string(action.rawValue) else { throw ValidationError("告警任务缺少一致结果") }
        operation = action
        if action == .alertRuleSave {
            let after = try AlertRule(raw: alertObject(report["after"]))
            guard Set(after.raw.keys) == ["id", "revision", "catalog_revision", "document"],
                  case let .int(expected)? = task.payload["expected_revision"], task.payload["rule_id"] == .string(after.id), after.revision == expected+1,
                  task.payload["catalog_revision"] == .int(after.catalogRevision), task.payload["document"] == .object(after.document) else { throw ValidationError("告警规则结果与原CAS、目录或正文不一致") }
            if expected == 0 { guard report["before"] == .null else { throw ValidationError("新规则原状态非空") } }
            else { let before = try AlertRule(raw: alertObject(report["before"])); guard before.id == after.id, before.revision == expected else { throw ValidationError("告警规则原修订不一致") } }
            rule = after; incident = nil
        } else {
            let before = try AlertIncident(raw: alertObject(report["before"])), after = try AlertIncident(raw: alertObject(report["after"]))
            guard before.resolvedAt == nil, after.resolvedAt == nil, task.payload["incident_id"] == .string(before.id), task.payload["expected_version"] == .int(before.version), after.version == before.version+1 else { throw ValidationError("告警管理结果原身份或版本不一致") }
            let changed: Set<String> = action == .alertAcknowledge ? ["version", "acknowledged_by", "acknowledged_at"] : ["version", "silenced_until"]
            guard before.raw.filter({ !changed.contains($0.key) }) == after.raw.filter({ !changed.contains($0.key) }) else { throw ValidationError("告警管理结果包含未审阅的状态变化") }
            if action == .alertAcknowledge { guard after.acknowledgedBy == task.actor, after.acknowledgedAt == task.createdAt else { throw ValidationError("告警确认身份或时间不一致") } }
            else {
                guard case let .int(seconds)? = task.payload["seconds"], after.silencedUntil == (seconds == 0 ? nil : task.createdAt+Double(seconds)) else { throw ValidationError("静默截止与原请求或服务端时间不一致") }
            }
            rule = nil; incident = after
        }
    }
}
