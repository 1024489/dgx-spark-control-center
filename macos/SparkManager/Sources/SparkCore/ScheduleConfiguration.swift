import Foundation

public extension OperationSubmission {
    func validateCurrentSchedule(_ current: ScheduledDefinition?) throws {
        try checkScheduleConfigurationPayload(action, payload)
        if let id = payload["schedule_id"] {
            guard let current, id == .string(current.id), payload["expected_revision"] == .int(current.revision) else { throw ValidationError("预约已更新或归档，请重新读取") }
            if action == .scheduleSave { _ = try current.saveParameters() }
        } else if current != nil { throw ValidationError("新建预约不能替代已有配置") }
    }
}

public extension ControllerCapabilities {
    func allowsScheduleConfiguration(_ action: ManagedOperation, payload: [String: RPCValue]) -> Bool {
        guard action.isScheduleConfiguration, schedules == true, role == "admin", scheduleTaskActions?.contains(action.rawValue) == true else { return false }
        if action == .scheduleArchive { return true }
        guard case let .object(document)? = payload["document"], case let .string(scheduledAction)? = document["action"],
              scheduledActions?.contains(scheduledAction) == true, case let .string(timezone)? = document["timezone"], scheduleTimezones?.contains(timezone) == true else { return false }
        if scheduledAction == "apply_mode" {
            guard executeModes, let controlGeneration, case let .object(target)? = document["payload"], target["control_generation"] == .string(controlGeneration) else { return false }
        }
        return true
    }
}

func checkScheduleConfigurationPayload(_ action: ManagedOperation, _ payload: [String: RPCValue]) throws {
    let required: Set<String> = action == .scheduleArchive ? ["schedule_id", "expected_revision"] : ["document"]
    let optional: Set<String> = action == .scheduleArchive ? [] : ["schedule_id", "expected_revision"]
    guard action.isScheduleConfiguration, required.isSubset(of: Set(payload.keys)), Set(payload.keys).isSubset(of: required.union(optional)),
          (payload["schedule_id"] == nil) == (payload["expected_revision"] == nil) else { throw ValidationError("预约请求字段缺失或CAS不完整") }
    if let id = payload["schedule_id"] {
        guard case let .string(id) = id, id.range(of: "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$", options: .regularExpression) != nil,
              case let .int(revision)? = payload["expected_revision"], (1...(action == .scheduleSave ? Int(Int32.max)-1 : Int(Int32.max))).contains(revision) else { throw ValidationError("预约身份或CAS修订无效") }
    }
    if action == .scheduleSave {
        guard case let .object(document)? = payload["document"] else { throw ValidationError("预约配置正文缺失") }
        try ScheduledDefinition.validateDocument(document)
    }
}

public struct ScheduleConfigurationOutcome {
    public let scheduleId: String
    public let revision: Int
    public let definition: ScheduledDefinition?
    public let archived: Bool
    public init(task: ManagedTask, checkpoints: [String: RPCValue]) throws {
        guard let action = ManagedOperation(rawValue: task.action), action.isScheduleConfiguration, task.status == "succeeded",
              case let .object(report)? = checkpoints["schedule"], Set(report.keys) == ["operation", "before", "after"], report["operation"] == .string(task.action),
              let after = report["after"] else { throw ValidationError("预约任务缺少一致成功结果") }
        try checkScheduleConfigurationPayload(action, task.payload)
        func decode(_ value: RPCValue?, editable: Bool = true) throws -> ScheduledDefinition {
            guard case let .object(raw) = value, !editable || Set(raw.keys) == ["id", "revision", "owner", "created_at", "document"] else { throw ValidationError("预约结果配置字段未知或不完整") }
            let d = try ScheduledDefinition(raw: raw)
            if editable { try ScheduledDefinition.validateDocument(d.document) }; return d
        }
        let prior = report["before"] == .null ? nil : try decode(report["before"], editable: action != .scheduleArchive)
        if action == .scheduleArchive {
            guard let prior, task.payload["schedule_id"] == .string(prior.id), task.payload["expected_revision"] == .int(prior.revision),
                  after == .object(["id": .string(prior.id), "revision": .int(prior.revision), "archived": .bool(true)]) else { throw ValidationError("预约归档结果不属于原修订") }
            scheduleId = prior.id; revision = prior.revision; definition = nil; archived = true
        } else {
            let d = try decode(after)
            guard d.owner == task.actor, d.createdAt == task.createdAt, .object(d.document) == task.payload["document"] else { throw ValidationError("预约保存结果与原身份或正文不一致") }
            if let prior {
                guard task.payload["schedule_id"] == .string(prior.id), task.payload["expected_revision"] == .int(prior.revision), d.id == prior.id, d.revision == prior.revision+1 else { throw ValidationError("预约保存结果与原CAS不一致") }
            } else {
                guard task.payload["schedule_id"] == nil, d.revision == 1 else { throw ValidationError("预约首版结果无效") }
            }
            scheduleId = d.id; revision = d.revision; definition = d; archived = false
        }
    }
}
