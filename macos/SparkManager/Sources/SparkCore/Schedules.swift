import Foundation

private func scheduleObject(_ value: RPCValue?) throws -> [String: RPCValue] {
    guard case let .object(raw) = value else { throw ValidationError("预约对象缺失或无效") }; return raw
}
private func scheduleText(_ value: RPCValue?, maximum: Int = 200, identifier: Bool = false, empty: Bool = false) throws -> String {
    guard case let .string(text) = value, (empty || !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty),
          text.unicodeScalars.count <= maximum, !text.unicodeScalars.contains(where: { $0.value < 32 }),
          !identifier || text.range(of: "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$", options: .regularExpression) != nil else { throw ValidationError("预约文本或身份无效") }; return text
}
private func scheduleInteger(_ value: RPCValue?, minimum: Int = 1, maximum: Int = Int.max) throws -> Int {
    guard case let .int(number) = value, (minimum...maximum).contains(number) else { throw ValidationError("预约整数或修订无效") }; return number
}
private func scheduleTime(_ value: RPCValue?) throws -> Double {
    let number: Double
    switch value { case let .int(n): number = Double(n); case let .number(n): number = n; default: throw ValidationError("预约时间缺失") }
    guard number.isFinite, (0...253_402_300_799).contains(number) else { throw ValidationError("预约时间超出范围") }; return number
}
private func scheduleBool(_ value: RPCValue?) throws -> Bool {
    guard case let .bool(flag) = value else { throw ValidationError("预约状态未知") }; return flag
}

/// 保存仅产生配置修订；实际执行由协调组件按确切修订触发。
public struct ScheduledDefinition: Decodable {
    public let raw: [String: RPCValue]
    public let id: String
    public let revision: Int
    public let owner: String
    public let createdAt: Double
    public let document: [String: RPCValue]
    public init(raw: [String: RPCValue]) throws {
        self.raw = raw; id = try scheduleText(raw["id"], identifier: true)
        revision = try scheduleInteger(raw["revision"], maximum: Int(Int32.max))
        owner = try scheduleText(raw["owner"]); createdAt = try scheduleTime(raw["created_at"])
        document = try scheduleObject(raw["document"])
        _ = try scheduleText(document["name"], maximum: 80)
        _ = try scheduleBool(document["enabled"])
    }
    public init(from decoder: Decoder) throws { try self.init(raw: scheduleObject(RPCValue(from: decoder))) }
    public static func validateDocument(_ d: [String: RPCValue]) throws {
        guard Set(d.keys) == ["name", "description", "action", "payload", "first_run_at", "interval_seconds", "timezone", "enabled", "grace_seconds"] else { throw ValidationError("预约配置字段不完整或包含不支持的字段") }
        _ = try scheduleText(d["name"], maximum: 80); _ = try scheduleText(d["description"], maximum: 2000, empty: true)
        _ = try scheduleTime(d["first_run_at"]); _ = try scheduleBool(d["enabled"])
        if d["interval_seconds"] != .null { _ = try scheduleInteger(d["interval_seconds"], minimum: 60, maximum: 2_592_000) }
        _ = try scheduleInteger(d["grace_seconds"], maximum: 300)
        guard [RPCValue.string("Asia/Shanghai"), .string("UTC")].contains(d["timezone"]) else { throw ValidationError("预约时区不支持") }
        let payload = try scheduleObject(d["payload"])
        switch d["action"] {
        case .string("create_backup"): guard payload.isEmpty else { throw ValidationError("预约备份必须为空参数") }
        case .string("inspect"): guard payload.isEmpty else { throw ValidationError("巡检预约必须为空参数") }
        case .string("apply_mode"):
            guard Set(payload.keys) == ["mode_id", "revision", "control_generation"] else { throw ValidationError("预约模式须绑定确切修订与控制版本") }
            _ = try scheduleText(payload["mode_id"], identifier: true)
            _ = try scheduleInteger(payload["revision"], maximum: Int(Int32.max))
            _ = try scheduleText(payload["control_generation"], maximum: 128)
        default: throw ValidationError("当前应用不支持该预约动作")
        }
    }
    public func saveParameters() throws -> [String: RPCValue] {
        guard Set(raw.keys) == ["id", "revision", "owner", "created_at", "document"], revision < Int(Int32.max) else { throw ValidationError("预约包含未来字段或修订已达上限，不能覆盖编辑") }
        try Self.validateDocument(document)
        return ["schedule_id": .string(id), "expected_revision": .int(revision), "document": .object(document)]
    }
}

public struct ScheduledItem: Identifiable {
    public var id: String { definition.id }
    public let sequence: Int
    public let definition: ScheduledDefinition
    public let archived: Bool
    public let runtime: [String: RPCValue]
    fileprivate init(raw: [String: RPCValue]) throws {
        sequence = try scheduleInteger(raw["seq"]); definition = try ScheduledDefinition(raw: scheduleObject(raw["definition"]))
        archived = try scheduleBool(raw["archived"]); runtime = try scheduleObject(raw["runtime"])
        guard try scheduleInteger(runtime["revision"]) == definition.revision else { throw ValidationError("预约调度状态与配置修订不一致") }
        _ = try scheduleInteger(runtime["next_index"], minimum: 0)
        for key in ["next_at", "last_at"] { if runtime[key] != .null { _ = try scheduleTime(runtime[key]) } }
        _ = try scheduleText(runtime["last_status"])
    }
}

public struct ScheduledPage: Decodable {
    public let items: [ScheduledItem]
    public let nextBefore: Int?
    public init(raw: [String: RPCValue]) throws {
        guard raw["schema_version"] == .int(1), case let .array(values) = raw["items"], values.count <= 200 else { throw ValidationError("预约列表版本或大小不支持") }
        items = try values.map { try ScheduledItem(raw: scheduleObject($0)) }
        nextBefore = raw["next_before"] == .null ? nil : try scheduleInteger(raw["next_before"])
        guard zip(items, items.dropFirst()).allSatisfy({ $0.sequence > $1.sequence }), Set(items.map(\.id)).count == items.count,
              nextBefore == nil || nextBefore == items.last?.sequence else { throw ValidationError("预约列表乱序、重复或游标不一致") }
    }
    public init(from decoder: Decoder) throws { try self.init(raw: scheduleObject(RPCValue(from: decoder))) }
}

public extension ScheduledPage {
    func validate(limit: Int, before: Int?, includeArchived: Bool) throws {
        guard (1...200).contains(limit), before == nil || before! > 0, items.count <= limit,
              items.allSatisfy({ (before == nil || $0.sequence < before!) && (includeArchived || !$0.archived) }) else { throw ValidationError("预约列表不属于本次查询范围") }
    }
}

public struct ScheduledRun: Decodable, Identifiable {
    public var isKnownNotSubmitted: Bool { ["missed", "skipped_authorization", "skipped_capability", "skipped_configuration", "skipped_overlap", "skipped_key_conflict"].contains(status) }
    public var id: Int { sequence }
    public let sequence: Int
    public let scheduleId: String
    public let revision: Int
    public let slotIndex: Int
    public let scheduledAt: Double
    public let observedAt: Double
    public let skippedSlots: Int
    public let status: String
    public let reason: String?
    public let taskId: String?
    public let taskStatus: String?
    public init(raw: [String: RPCValue]) throws {
        sequence = try scheduleInteger(raw["seq"]); scheduleId = try scheduleText(raw["schedule_id"], identifier: true)
        revision = try scheduleInteger(raw["revision"], maximum: Int(Int32.max)); slotIndex = try scheduleInteger(raw["slot_index"], minimum: 0)
        scheduledAt = try scheduleTime(raw["scheduled_at"]); observedAt = try scheduleTime(raw["observed_at"])
        skippedSlots = try scheduleInteger(raw["skipped_slots"], minimum: 0); status = try scheduleText(raw["status"])
        reason = raw["reason"] == .null ? nil : try scheduleText(raw["reason"])
        taskId = raw["task_id"] == .null ? nil : try scheduleText(raw["task_id"], identifier: true)
        taskStatus = raw["task_status"] == .null ? nil : try scheduleText(raw["task_status"])
        guard (taskId == nil) == (taskStatus == nil), status != "submitted" || taskId != nil else { throw ValidationError("预约发生记录与原任务关联不完整") }
        if status == "submitted" {
            guard reason == nil else { throw ValidationError("入队记录不能同时声明跳过原因") }
        } else if isKnownNotSubmitted {
            guard taskId == nil, reason != nil else { throw ValidationError("错过或跳过的预约不能关联执行任务，且必须说明原因") }
        }
    }
    public init(from decoder: Decoder) throws { try self.init(raw: scheduleObject(RPCValue(from: decoder))) }
}

public struct ScheduledRunPage: Decodable {
    public let items: [ScheduledRun]
    public let nextBefore: Int?
    public init(raw: [String: RPCValue]) throws {
        guard raw["schema_version"] == .int(1), case let .array(values) = raw["items"], values.count <= 200 else { throw ValidationError("预约发生历史版本或大小不支持") }
        items = try values.map { try ScheduledRun(raw: scheduleObject($0)) }
        nextBefore = raw["next_before"] == .null ? nil : try scheduleInteger(raw["next_before"])
        guard zip(items, items.dropFirst()).allSatisfy({ $0.sequence > $1.sequence }), nextBefore == nil || nextBefore == items.last?.sequence else { throw ValidationError("预约发生历史乱序或游标不一致") }
    }
    public init(from decoder: Decoder) throws { try self.init(raw: scheduleObject(RPCValue(from: decoder))) }
    public func validate(limit: Int, before: Int?, scheduleId: String?) throws {
        if let scheduleId { _ = try scheduleText(.string(scheduleId), identifier: true) }
        guard (1...200).contains(limit), before == nil || before! > 0, items.count <= limit,
              items.allSatisfy({ (before == nil || $0.sequence < before!) && (scheduleId == nil || $0.scheduleId == scheduleId) }) else { throw ValidationError("预约发生历史不属于本次查询范围") }
    }
}
