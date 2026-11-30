import Foundation

extension ControllerCapabilities {
    public func allowsConfiguration(_ action: ManagedOperation) -> Bool {
        (action.isModeConfiguration || action == .registrySave) && authorModes && role == "admin" && configurationTaskActions?.contains(action.rawValue) == true
    }
    public func allowsModeConfiguration(_ action: ManagedOperation) -> Bool {
        action.isModeConfiguration && allowsConfiguration(action)
    }
}

func checkModeConfigurationPayload(_ action: ManagedOperation, _ payload: [String: RPCValue]) throws {
    func fields(_ required: Set<String>, _ optional: Set<String> = []) throws {
        guard required.isSubset(of: Set(payload.keys)), Set(payload.keys).isSubset(of: required.union(optional)) else { throw ValidationError("模式配置请求字段缺失或不支持") }
    }
    func identifier(_ key: String) throws {
        guard case let .string(value)? = payload[key], value.range(of: "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$", options: .regularExpression) != nil else { throw ValidationError("模式配置对象身份无效") }
    }
    func revision(_ key: String, increment: Bool = false) throws {
        guard case let .int(value)? = payload[key], (1...(increment ? Int(Int32.max)-1 : Int(Int32.max))).contains(value) else { throw ValidationError("模式配置修订无效") }
    }
    switch action {
    case .modeSave:
        try fields(["document"], ["mode_id", "expected_revision", "catalog_revision"])
        guard (payload["mode_id"] == nil) == (payload["expected_revision"] == nil) else { throw ValidationError("编辑模式需要原身份及修订") }
        if payload["mode_id"] != nil { try identifier("mode_id"); try revision("expected_revision", increment: true) }
        if payload["catalog_revision"] != nil { try revision("catalog_revision") }
        guard case let .object(document)? = payload["document"], Set(document.keys) == ["name", "description", "scope", "desired"],
              case let .string(name)? = document["name"], case let .string(description)? = document["description"],
              case let .array(scope)? = document["scope"], case let .object(desired)? = document["desired"] else { throw ValidationError("模式配置正文无效") }
        let nodes: [String] = try scope.map { guard case let .string(id) = $0 else { throw ValidationError("模式设备范围无效") }; return id }
        let targets: [String: String] = try desired.mapValues { guard case let .string(state) = $0 else { throw ValidationError("模式服务目标无效") }; return state }
        _ = try ModeDraft(name: name, description: description, scope: nodes, desired: targets).parameters(editing: nil, catalog: nil)
    case .modeClone:
        try fields(["mode_id", "revision", "name"]); try identifier("mode_id"); try revision("revision")
        guard case let .string(name)? = payload["name"], !name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              name.unicodeScalars.count <= 80, !name.unicodeScalars.contains(where: { $0.value < 32 }) else { throw ValidationError("复制模式名称无效") }
    case .modeArchive:
        try fields(["mode_id", "expected_revision"]); try identifier("mode_id"); try revision("expected_revision")
    default: throw ValidationError("不支持的模式配置动作")
    }
}

public struct ModeConfigurationOutcome {
    public let operation: ManagedOperation
    public let before: ModeRevision?
    public let mode: ModeRevision?
    public let modeId: String
    public let revision: Int
    public let archived: Bool

    public init(task: ManagedTask, checkpoints: [String: RPCValue]) throws {
        guard let operation = ManagedOperation(rawValue: task.action), operation.isModeConfiguration, task.status == "succeeded",
              case let .object(report)? = checkpoints["configuration"], Set(report.keys) == ["kind", "operation", "before", "after"],
              report["kind"] == .string("mode"), report["operation"] == .string(operation.rawValue), let after = report["after"] else { throw ValidationError("配置任务缺少一致的成功结果") }
        try checkModeConfigurationPayload(operation, task.payload)
        func decode(_ value: RPCValue) throws -> ModeRevision {
            let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
            let mode = try decoder.decode(ModeRevision.self, from: JSONEncoder().encode(value))
            _ = try ModeHistory.request(mode: mode, revision: mode.revision)
            return mode
        }
        func document(_ mode: ModeRevision, name: String? = nil) throws -> RPCValue? {
            try mode.validateEditable()
            return try ModeDraft(name: name ?? mode.name, description: mode.description, scope: mode.scope, desired: mode.desired).parameters(editing: nil, catalog: nil)["document"]
        }
        let prior: ModeRevision?
        if report["before"] == .null { prior = nil }
        else if let value = report["before"] { prior = try decode(value) }
        else { throw ValidationError("配置结果缺少原状态") }
        let completed: ModeRevision?, id: String, revision: Int
        switch operation {
        case .modeArchive:
            guard let prior, task.payload["mode_id"] == .string(prior.id), task.payload["expected_revision"] == .int(prior.revision),
                  after == .object(["id": .string(prior.id), "revision": .int(prior.revision), "archived": .bool(true)]) else { throw ValidationError("归档结果与原模式修订不一致") }
            completed = nil; id = prior.id; revision = prior.revision
        case .modeSave:
            let value = try decode(after)
            guard try document(value) == task.payload["document"], value.catalogRevision.map(RPCValue.int) == task.payload["catalog_revision"] else { throw ValidationError("保存结果与原配置正文或目录不一致") }
            if case let .string(originalID)? = task.payload["mode_id"], case let .int(expected)? = task.payload["expected_revision"] {
                guard let prior, prior.id == originalID, prior.revision == expected, value.id == originalID, value.revision == expected+1 else { throw ValidationError("保存结果与原模式修订不一致") }
            } else { guard prior == nil, value.revision == 1 else { throw ValidationError("新模式缺少首版结果") } }
            completed = value; id = value.id; revision = value.revision
        case .modeClone:
            let value = try decode(after)
            guard let prior, task.payload["mode_id"] == .string(prior.id), task.payload["revision"] == .int(prior.revision),
                  case let .string(name)? = task.payload["name"], value.id != prior.id, value.revision == 1,
                  try document(value) == document(prior, name: name), value.catalogRevision == prior.catalogRevision else { throw ValidationError("复制结果与原修订不一致") }
            completed = value; id = value.id; revision = value.revision
        default: throw ValidationError("不支持的配置结果")
        }
        self.operation = operation; self.before = prior; self.mode = completed
        modeId = id; self.revision = revision; archived = operation == .modeArchive
    }
}

public struct ModeApplicationStatus: Equatable {
    public let modeID: String, revision: Int, appliedAt: Double, taskID: String
    public init(modeID: String, revision: Int, appliedAt: Double, taskID: String) {
        self.modeID = modeID; self.revision = revision; self.appliedAt = appliedAt; self.taskID = taskID
    }
    /// 按最近一次成功应用的任务推断当前运行模式；不是设备实时状态的权威结论。
    public static func latest(from tasks: [ManagedTask]) -> ModeApplicationStatus? {
        let succeeded = tasks.filter { $0.action == "apply_mode" && $0.status == "succeeded" }
        guard let task = succeeded.max(by: { $0.createdAt == $1.createdAt ? $0.id < $1.id : $0.createdAt < $1.createdAt }) else { return nil }
        guard case let .string(modeID)? = task.payload["mode_id"], case let .int(revision)? = task.payload["revision"] else { return nil }
        return ModeApplicationStatus(modeID: modeID, revision: revision, appliedAt: task.createdAt, taskID: task.id)
    }
}

public struct ModeSwitchActivity: Equatable {
    public let taskID: String, modeID: String, status: String, createdAt: Double
    public var isTerminal: Bool { ["succeeded", "failed", "cancelled", "rolled_back"].contains(status) }
    public var isActive: Bool { ["queued", "checking", "waiting_drain", "running", "verifying", "rolling_back"].contains(status) }
    public var phaseText: String { TaskStatusText.label(status) }
    /// 最近一次模式应用任务（任意状态）：切换进行中展示进度，终态失败需要明确提示。
    public static func latest(from tasks: [ManagedTask]) -> ModeSwitchActivity? {
        let applies = tasks.filter { $0.action == "apply_mode" }
        guard let task = applies.max(by: { $0.createdAt == $1.createdAt ? $0.id < $1.id : $0.createdAt < $1.createdAt }) else { return nil }
        guard case let .string(modeID)? = task.payload["mode_id"] else { return nil }
        return ModeSwitchActivity(taskID: task.id, modeID: modeID, status: task.status, createdAt: task.createdAt)
    }
}
