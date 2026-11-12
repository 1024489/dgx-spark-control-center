import Foundation

public struct ModeSubmission: Codable, Identifiable {
    public var id: String { key }
    public let key: String
    public let modeId: String
    public let revision: Int
    public let controlGeneration: String
    public let controller: NodeConnection
    public let createdAt: Date

    public init(mode: ModeRevision, plan: ModePlan, controller: NodeConnection, receivedAt: Date, now: Date = Date()) throws {
        guard (0...120).contains(now.timeIntervalSince(receivedAt)), plan.modeId == mode.id, plan.modeRevision == mode.revision,
              mode.catalogRevision != nil, plan.catalogRevision == mode.catalogRevision,
              Set(plan.scope) == Set(mode.scope), plan.scope.count == mode.scope.count, plan.desired == mode.desired,
              let generation = plan.controlGeneration, !generation.isEmpty else {
            throw ValidationError("预览已过期、模板修订不匹配或控制权尚未交接，请重新检查")
        }
        self.key = UUID().uuidString; self.modeId = mode.id; self.revision = mode.revision
        self.controlGeneration = generation; self.controller = controller; self.createdAt = now
        try validate()
    }

    public var payload: [String: RPCValue] {
        ["mode_id": .string(modeId), "revision": .int(revision), "control_generation": .string(controlGeneration)]
    }

    public var parameters: [String: RPCValue] {
        ["key": .string(key), "action": .string("apply_mode"), "payload": .object(payload)]
    }

    public func validate() throws {
        try controller.validate()
        func validID(_ value: String) -> Bool { value.range(of: "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$", options: .regularExpression) != nil }
        guard validID(key), validID(modeId), validID(controlGeneration), (1...Int(Int32.max)).contains(revision),
              createdAt.timeIntervalSince1970.isFinite, createdAt.timeIntervalSince1970 >= 0 else {
            throw ValidationError("待确认提交记录无效，已停止自动处理")
        }
    }

    public func validateForRetry(now: Date = Date()) throws {
        try validate()
        guard (0...120).contains(now.timeIntervalSince(createdAt)) else {
            throw ValidationError("提交确认已过期；请先查询原任务，或撤销未受理请求后重新检查")
        }
    }

    public func matchesController(_ current: NodeConnection) -> Bool {
        controller.id == current.id && controller.host.lowercased() == current.host.lowercased() && controller.user == current.user &&
        controller.sshAlias == current.sshAlias && controller.sshPort == current.sshPort && controller.identityFile == current.identityFile && controller.python == current.python
    }

    public func validateAccepted(_ task: ManagedTask) throws {
        guard task.action == "apply_mode", task.idemKey == key, task.payload == payload else {
            throw ValidationError("返回任务与原提交不匹配，已保留待确认记录")
        }
    }
}
