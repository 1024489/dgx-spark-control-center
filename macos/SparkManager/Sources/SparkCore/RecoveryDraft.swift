import Foundation

public struct RecoveryDraftRequest: Codable, Equatable {
    public let key: String, taskID: String, originalPlanSHA: String, identity: String
    public let controller: NodeConnection
    public let choice: [String: RPCValue]
    public let createdAt: Date

    public static func == (left: Self, right: Self) -> Bool {
        left.key.utf8.elementsEqual(right.key.utf8) && left.taskID == right.taskID && left.originalPlanSHA == right.originalPlanSHA && left.identity.utf8.elementsEqual(right.identity.utf8) && left.controller == right.controller && left.choice == right.choice && left.createdAt == right.createdAt
    }

    public init(taskID: String, originalPlanSHA: String, identity: String, controller: NodeConnection, choice: [String: RPCValue], key: String = UUID().uuidString, createdAt: Date = Date()) throws {
        self.key = key; self.taskID = taskID; self.originalPlanSHA = originalPlanSHA
        self.identity = identity; self.controller = controller; self.choice = choice; self.createdAt = createdAt
        try validate()
    }

    public var parameters: [String: RPCValue] { ["task_id": .string(taskID), "key": .string(key), "choice": .object(choice), "expected_actor": .string(identity)] }
    public var findParameters: [String: RPCValue] { ["task_id": .string(taskID), "key": .string(key)] }
    public var withdrawParameters: [String: RPCValue] { ["task_id": .string(taskID), "key": .string(key), "expected_actor": .string(identity)] }
    public func matchesController(_ current: NodeConnection) -> Bool { sameController(controller, current) }

    public func validate() throws {
        try controller.validate()
        func matches(_ value: String, _ pattern: String) -> Bool { value.range(of: pattern, options: .regularExpression) != nil }
        guard matches(taskID, "^[0-9a-f]{32}$"), matches(originalPlanSHA, "^[0-9a-f]{64}$"),
              !key.isEmpty, key.unicodeScalars.count <= 200, !key.unicodeScalars.contains(where: { $0.value < 32 }), !identity.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              identity.count <= 200, !identity.unicodeScalars.contains(where: { $0.value < 32 || $0.value == 127 }),
              createdAt.timeIntervalSince1970.isFinite, createdAt.timeIntervalSince1970 >= 0 else { throw ValidationError("待确认恢复草案身份或来源无效") }
        switch choice["policy"] {
        case .string("manual"):
            guard Set(choice.keys) == ["policy"] else { throw ValidationError("人工恢复选择包含未知字段") }
        case .string("approved_mode"):
            guard Set(choice.keys) == ["policy", "mode_id", "revision", "approval_id", "mode_sha256"],
                  case let .string(modeID)? = choice["mode_id"], matches(modeID, "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"),
                  case let .int(revision)? = choice["revision"], (1...Int(Int32.max)).contains(revision),
                  case let .string(approvalID)? = choice["approval_id"], matches(approvalID, "^[0-9a-f]{32}$"),
                  case let .string(sha)? = choice["mode_sha256"], matches(sha, "^[0-9a-f]{64}$") else { throw ValidationError("已批准模式选择无效") }
        default: throw ValidationError("恢复草案方式不支持")
        }
        _ = try RPCCodec.request(id: UUID().uuidString, method: "maintenance.recovery.draft", params: parameters)
    }
}
