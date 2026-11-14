import Foundation

public struct MaintenanceCompletionRequest: Codable, Equatable {
    public let key: String, taskID: String, nodeID: String, identity: String, previewID: String, planSHA: String, originalPlanSHA: String
    public let controller: NodeConnection
    public let createdAt: Date, previewExpiresAt: Double
    public let replaceRequestID: String?, replacedKey: String?, replacedPreviewID: String?, replacedPlanSHA: String?
    public let replacedPreviewExpiresAt: Double?
    public let replacedSnapshot: Data?

    public init(preview: MaintenanceCompletionPreview, identity: String, controller: NodeConnection, key: String = UUID().uuidString, createdAt: Date = Date(), replaceRequestID: String? = nil, replacing: MaintenanceCompletionRequest? = nil) throws {
        self.key = key; taskID = preview.taskID; nodeID = preview.nodeID; self.identity = identity
        previewID = preview.previewID; planSHA = preview.sha256; originalPlanSHA = preview.originalPlanSHA
        self.controller = controller; self.createdAt = createdAt; previewExpiresAt = preview.expiresAt
        self.replaceRequestID = replaceRequestID; replacedKey = replacing?.key; replacedPreviewID = replacing?.previewID; replacedPlanSHA = replacing?.planSHA; replacedPreviewExpiresAt = replacing?.previewExpiresAt
        replacedSnapshot = try replacing.map { try JSONEncoder().encode($0) }
        guard preview.identity.utf8.elementsEqual(identity.utf8), preview.isFresh(at: createdAt) else { throw ValidationError("收尾候选身份已变化或确认已过期") }
        if let replacing {
            try replacing.validate()
            guard replacing.taskID == preview.taskID, replacing.nodeID == preview.nodeID, replacing.originalPlanSHA == preview.originalPlanSHA, replacing.identity.utf8.elementsEqual(identity.utf8), replacing.matchesController(controller), createdAt.timeIntervalSince1970 > replacing.previewExpiresAt, preview.isFresh(at: createdAt) else { throw ValidationError("新候选与过期原收尾的身份、范围或时限不符") }
        }
        try validate()
    }
    public static func == (lhs: Self, rhs: Self) -> Bool {
        let sameReplacedKey: Bool
        switch (lhs.replacedKey, rhs.replacedKey) { case (nil, nil): sameReplacedKey = true; case let (left?, right?): sameReplacedKey = left.utf8.elementsEqual(right.utf8); default: sameReplacedKey = false }
        return lhs.key.utf8.elementsEqual(rhs.key.utf8) && lhs.identity.utf8.elementsEqual(rhs.identity.utf8) && lhs.taskID == rhs.taskID && lhs.nodeID == rhs.nodeID && lhs.previewID == rhs.previewID && lhs.planSHA == rhs.planSHA && lhs.originalPlanSHA == rhs.originalPlanSHA && lhs.controller == rhs.controller && lhs.createdAt == rhs.createdAt && lhs.previewExpiresAt == rhs.previewExpiresAt && lhs.replaceRequestID == rhs.replaceRequestID && sameReplacedKey && lhs.replacedPreviewID == rhs.replacedPreviewID && lhs.replacedPlanSHA == rhs.replacedPlanSHA && lhs.replacedPreviewExpiresAt == rhs.replacedPreviewExpiresAt && lhs.replacedSnapshot == rhs.replacedSnapshot
    }
    public var parameters: [String: RPCValue] {
        var result: [String: RPCValue] = ["task_id": .string(taskID), "key": .string(key), "preview_id": .string(previewID), "plan_sha256": .string(planSHA), "expected_actor": .string(identity)]
        if let replaceRequestID { result["replace_request_id"] = .string(replaceRequestID) }; return result
    }
    public var findParameters: [String: RPCValue] { ["task_id": .string(taskID), "key": .string(key), "expected_actor": .string(identity)] }
    public var withdrawalParameters: [String: RPCValue] { ["task_id": .string(taskID), "key": .string(key), "preview_id": .string(previewID), "plan_sha256": .string(planSHA), "expected_actor": .string(identity)] }
    public var previousFindParameters: [String: RPCValue]? {
        guard let replacedKey else { return nil }
        return ["task_id": .string(taskID), "key": .string(replacedKey), "expected_actor": .string(identity)]
    }
    public func previousState(_ raw: [String: RPCValue]) throws -> String {
        try validate()
        guard let replaceRequestID, let replacedKey, let replacedPreviewID, let replacedPlanSHA, let replacedPreviewExpiresAt,
              Set(raw.keys) == ["intent"], case let .object(value)? = raw["intent"],
              Set(value.keys) == ["request_id", "request_key", "parent_task_id", "node_id", "preview_id", "plan_sha256", "created_at", "state", "services_restored", "business_verified"],
              case let .string(foundKey)? = value["request_key"], foundKey.utf8.elementsEqual(replacedKey.utf8), case let .string(status)? = value["state"], ["accepted", "sending", "confirmed", "replaced"].contains(status),
              value["request_id"] == .string(replaceRequestID), value["parent_task_id"] == .string(taskID), value["node_id"] == .string(nodeID), value["preview_id"] == .string(replacedPreviewID), value["plan_sha256"] == .string(replacedPlanSHA), value["services_restored"] == .bool(false), value["business_verified"] == .bool(false) else { throw ValidationError("被替换的原收尾查询结果不一致") }
        let time: Double
        switch value["created_at"] { case let .int(n)?: time = Double(n); case let .number(n)?: time = n; default: throw ValidationError("原收尾受理时间无效") }
        guard time.isFinite, time >= 0, time <= replacedPreviewExpiresAt else { throw ValidationError("原收尾受理时间与原候选不符") }
        return status
    }
    public var method: String { replaceRequestID == nil ? "maintenance.completion.accept" : "maintenance.completion.replace" }
    public func matchesController(_ current: NodeConnection) -> Bool { sameController(controller, current) }
    public func previousRequest() throws -> MaintenanceCompletionRequest? {
        try validate()
        guard let replacedSnapshot else { return nil }
        return try JSONDecoder().decode(MaintenanceCompletionRequest.self, from: replacedSnapshot)
    }
    public func validate() throws { try validate(depth: 0) }
    private func validate(depth: Int) throws {
        guard depth <= 32 else { throw ValidationError("原收尾替换历史超过上限") }
        try controller.validate()
        func match(_ value: String, _ pattern: String) -> Bool { value.range(of: pattern, options: .regularExpression) != nil }
        func text(_ value: String) -> Bool { !value.isEmpty && value.unicodeScalars.count <= 200 && !value.unicodeScalars.contains { $0.value < 32 || $0.value == 127 } }
        guard text(key), text(identity), match(taskID, "^[0-9a-f]{32}$"), match(previewID, "^[0-9a-f]{32}$"), match(nodeID, "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"), match(planSHA, "^[0-9a-f]{64}$"), match(originalPlanSHA, "^[0-9a-f]{64}$"), createdAt.timeIntervalSince1970.isFinite, createdAt.timeIntervalSince1970 >= 0, previewExpiresAt.isFinite, createdAt.timeIntervalSince1970 <= previewExpiresAt else { throw ValidationError("原收尾请求身份或来源无效") }
        if let replaceRequestID, let replacedKey, let replacedPreviewID, let replacedPlanSHA, let replacedPreviewExpiresAt, let replacedSnapshot {
            guard match(replaceRequestID, "^[0-9a-f]{32}$"), text(replacedKey), !key.utf8.elementsEqual(replacedKey.utf8), match(replacedPreviewID, "^[0-9a-f]{32}$"), match(replacedPlanSHA, "^[0-9a-f]{64}$"), replacedPreviewExpiresAt.isFinite, replacedPreviewExpiresAt >= 0, createdAt.timeIntervalSince1970 > replacedPreviewExpiresAt else { throw ValidationError("被替换的原收尾身份无效") }
            guard !replacedSnapshot.isEmpty, replacedSnapshot.count <= 1_048_576 else { throw ValidationError("被替换的原收尾记录大小无效") }
            let previous = try JSONDecoder().decode(MaintenanceCompletionRequest.self, from: replacedSnapshot)
            try previous.validate(depth: depth + 1)
            guard previous.key.utf8.elementsEqual(replacedKey.utf8), previous.identity.utf8.elementsEqual(identity.utf8), previous.taskID == taskID, previous.nodeID == nodeID, previous.originalPlanSHA == originalPlanSHA, previous.matchesController(controller), previous.previewID == replacedPreviewID, previous.planSHA == replacedPlanSHA, previous.previewExpiresAt == replacedPreviewExpiresAt else { throw ValidationError("被替换的原收尾快照不一致") }
        } else if replaceRequestID != nil || replacedKey != nil || replacedPreviewID != nil || replacedPlanSHA != nil || replacedPreviewExpiresAt != nil || replacedSnapshot != nil { throw ValidationError("被替换的原收尾身份不完整") }
        _ = try RPCCodec.request(id: UUID().uuidString, method: method, params: parameters)
    }
}

public struct MaintenanceCompletionWithdrawal {
    public let withdrawn: Bool, intent: MaintenanceCompletionReceipt?
    private let boundRequest: MaintenanceCompletionRequest
    public func matches(_ request: MaintenanceCompletionRequest) -> Bool { boundRequest == request }
    public init(raw: [String: RPCValue], request: MaintenanceCompletionRequest) throws {
        try request.validate(); boundRequest = request
        guard Set(raw.keys) == ["withdrawn", "task_id", "key", "preview_id", "plan_sha256", "actor", "intent"],
              case let .bool(value)? = raw["withdrawn"], case let .string(key)? = raw["key"], key.utf8.elementsEqual(request.key.utf8), case let .string(actor)? = raw["actor"], actor.utf8.elementsEqual(request.identity.utf8),
              raw["task_id"] == .string(request.taskID), raw["preview_id"] == .string(request.previewID), raw["plan_sha256"] == .string(request.planSHA) else { throw ValidationError("原收尾撤回回执范围不一致") }
        withdrawn = value
        if value {
            guard raw["intent"] == .null else { throw ValidationError("撤回成功不能同时包含原意图") }; intent = nil
        } else {
            let parsed = try MaintenanceCompletionReceipt(raw: ["intent": raw["intent"] ?? .null], request: request)
            guard parsed.state != nil else { throw ValidationError("已受理的原收尾缺少回执") }; intent = parsed
        }
    }
}

public struct MaintenanceCompletionReceipt {
    public let requestID: String?, state: String?
    private let boundRequest: MaintenanceCompletionRequest
    public func matches(_ request: MaintenanceCompletionRequest) -> Bool { boundRequest == request }
    public init(raw: [String: RPCValue], request: MaintenanceCompletionRequest) throws {
        try request.validate(); boundRequest = request
        guard Set(raw.keys) == ["intent"] else { throw ValidationError("原收尾查询结果包含未知字段") }
        if raw["intent"] == .null { requestID = nil; state = nil; return }
        guard case let .object(value)? = raw["intent"], Set(value.keys) == ["request_id", "request_key", "parent_task_id", "node_id", "preview_id", "plan_sha256", "created_at", "state", "services_restored", "business_verified"], case let .string(id)? = value["request_id"], id.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil, case let .string(foundKey)? = value["request_key"], foundKey.utf8.elementsEqual(request.key.utf8), case let .string(status)? = value["state"], ["accepted", "sending", "confirmed", "replaced"].contains(status), value["parent_task_id"] == .string(request.taskID), value["node_id"] == .string(request.nodeID), value["preview_id"] == .string(request.previewID), value["plan_sha256"] == .string(request.planSHA), value["services_restored"] == .bool(false), value["business_verified"] == .bool(false) else { throw ValidationError("原收尾回执与待确认请求不一致") }
        let time: Double
        switch value["created_at"] { case let .int(n)?: time = Double(n); case let .number(n)?: time = n; default: throw ValidationError("原收尾受理时间无效") }
        guard time.isFinite, time >= 0, time <= request.previewExpiresAt else { throw ValidationError("原收尾受理时间无效") }
        requestID = id; state = status
    }
}

public enum MaintenanceCompletionResolution: Equatable {
    case notFound, submit, accepted, sending, confirmed, replaced

    public static func decide(request: MaintenanceCompletionRequest, result: [String: RPCValue], previous: [String: RPCValue]?, allowSubmit: Bool, writeAvailable: Bool, now: Date = Date()) throws -> Self {
        let receipt = try MaintenanceCompletionReceipt(raw: result, request: request)
        switch receipt.state {
        case "accepted": return .accepted
        case "sending": return .sending
        case "confirmed": return .confirmed
        case "replaced": return .replaced
        case nil:
            guard allowSubmit else { return .notFound }
            guard writeAvailable, now.timeIntervalSince1970.isFinite, now.timeIntervalSince1970 >= request.createdAt.timeIntervalSince1970 - 5, now.timeIntervalSince1970 <= request.previewExpiresAt else { throw ValidationError("原收尾候选已过期或当前写入能力不可用") }
            if request.replaceRequestID != nil {
                guard let previous, try request.previousState(previous) == "accepted", let expires = request.replacedPreviewExpiresAt, now.timeIntervalSince1970 > expires else { throw ValidationError("被替换的原收尾尚未过期、已领取或未能核实") }
            } else if previous != nil { throw ValidationError("普通收尾请求不能附带其他原意图") }
            return .submit
        default: throw ValidationError("原收尾状态不支持")
        }
    }
}
