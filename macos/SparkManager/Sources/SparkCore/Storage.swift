import Foundation
import CryptoKit

private func storageObject(_ value: RPCValue?) throws -> [String: RPCValue] {
    guard case let .object(v) = value else { throw ValidationError("存储对象缺失或格式无效") }; return v
}
private func storageFields(_ raw: [String: RPCValue], _ keys: Set<String>) throws {
    guard Set(raw.keys) == keys else { throw ValidationError("存储字段缺失或当前应用不支持") }
}
private func storageInt(_ value: RPCValue?, minimum: Int = 0, maximum: Int = Int.max) throws -> Int {
    guard case let .int(n) = value, (minimum...maximum).contains(n) else { throw ValidationError("存储整数或大小无效") }; return n
}
private func storageText(_ value: RPCValue?, pattern: String? = nil) throws -> String {
    guard case let .string(s) = value, !s.isEmpty, s.utf8.count <= 200, !s.unicodeScalars.contains(where: { $0.value < 32 }), pattern == nil || s.range(of: pattern!, options: .regularExpression) != nil else { throw ValidationError("存储文本或身份无效") }; return s
}
private let storageID = "^[0-9a-f]{32}$", storageHash = "^[0-9a-f]{64}$"
private func storageTime(_ value: RPCValue?) throws -> Double {
    let n: Double
    switch value { case let .int(v): n = Double(v); case let .number(v): n = v; default: throw ValidationError("存储时间格式无效") }
    guard n.isFinite, (0...253_402_300_799).contains(n) else { throw ValidationError("存储时间无效") }; return n
}
private func storageStrings(_ value: RPCValue?, maximum: Int) throws -> [String] {
    guard case let .array(values) = value, values.count <= maximum else { throw ValidationError("存储列表缺失或超限") }
    let result = try values.map { try storageText($0) }
    guard Set(result).count == result.count else { throw ValidationError("存储条目重复") }; return result
}
private func storageIdentity(_ value: RPCValue?, count: Int) throws -> [Int] {
    guard case let .array(values) = value, values.count == count else { throw ValidationError("清理文件身份不完整") }
    return try values.map { try storageInt($0) }
}

private func storageCanonical(_ value: RPCValue, key: String? = nil) throws -> String {
    // Python的此计划只有下载保护时间使用float；即使值为整秒也必须保留.0。
    if key == "protected_until" { return String(try storageTime(value)) }
    switch value {
    case let .object(fields):
        return "{" + (try fields.keys.sorted().map { try storageCanonical(.string($0)) + ":" + storageCanonical(fields[$0]!, key: $0) }).joined(separator: ",") + "}"
    case let .array(values): return "[" + (try values.map { try storageCanonical($0) }).joined(separator: ",") + "]"
    case let .int(n): return String(n)
    case .number: throw ValidationError("清理指纹出现不支持的浮点字段")
    default:
        let encoder = JSONEncoder(); encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return String(decoding: try encoder.encode(value), as: UTF8.self)
    }
}

public struct StorageSummary: Decodable {
    public let totalBytes: Int, freeBytes: Int, registeredBackups: Int, availableBackupBytes: Int
    public let complete: Bool
    public let uncovered: [String]
    public init(raw: [String: RPCValue]) throws {
        try storageFields(raw, ["schema_version", "scope", "filesystem", "registered_backups", "available_backup_bytes", "complete", "uncovered"])
        guard raw["schema_version"] == .int(1), raw["scope"] == .string("controller_managed_backups"), case let .bool(done) = raw["complete"] else { throw ValidationError("存储统计范围或版本不支持") }
        let fs = try storageObject(raw["filesystem"]); try storageFields(fs, ["total_bytes", "free_bytes"])
        totalBytes = try storageInt(fs["total_bytes"]); freeBytes = try storageInt(fs["free_bytes"], maximum: totalBytes)
        registeredBackups = try storageInt(raw["registered_backups"], maximum: 10_000); availableBackupBytes = try storageInt(raw["available_backup_bytes"])
        complete = done; uncovered = try storageStrings(raw["uncovered"], maximum: 100)
    }
    public init(from decoder: Decoder) throws { try self.init(raw: storageObject(RPCValue(from: decoder))) }
}

public struct StorageArtifact: Decodable, Identifiable {
    public let raw: [String: RPCValue]
    public let id: String, sha256: String, state: String
    public let sequence: Int, bytes: Int
    public let createdAt: Double
    public var previewParameters: [String: RPCValue] { ["backup_id": .string(id), "sha256": .string(sha256)] }
    public init(raw: [String: RPCValue]) throws {
        try storageFields(raw, ["backup_id", "seq", "bytes", "sha256", "created_at", "state"])
        self.raw = raw; id = try storageText(raw["backup_id"], pattern: storageID); sha256 = try storageText(raw["sha256"], pattern: storageHash)
        sequence = try storageInt(raw["seq"], minimum: 1); bytes = try storageInt(raw["bytes"], minimum: 1, maximum: 1_090_519_040); createdAt = try storageTime(raw["created_at"])
        state = try storageText(raw["state"])
        guard ["available", "missing", "changed", "cleaning", "removed"].contains(state) else { throw ValidationError("归档状态当前无法识别") }
    }
    public init(from decoder: Decoder) throws { try self.init(raw: storageObject(RPCValue(from: decoder))) }
}

public struct StoragePage: Decodable {
    public let items: [StorageArtifact]
    public let nextBefore: Int?
    public init(raw: [String: RPCValue]) throws {
        try storageFields(raw, ["schema_version", "items", "next_before"])
        guard raw["schema_version"] == .int(1), case let .array(values) = raw["items"], values.count <= 200 else { throw ValidationError("存储列表版本或大小不支持") }
        items = try values.map { try StorageArtifact(raw: storageObject($0)) }; nextBefore = raw["next_before"] == .null ? nil : try storageInt(raw["next_before"], minimum: 1)
        guard zip(items, items.dropFirst()).allSatisfy({ $0.sequence > $1.sequence }), Set(items.map(\.id)).count == items.count, nextBefore == nil || nextBefore == items.last?.sequence else { throw ValidationError("存储列表重复、乱序或游标不符") }
    }
    public init(from decoder: Decoder) throws { try self.init(raw: storageObject(RPCValue(from: decoder))) }
    public func validate(limit: Int, before: Int?) throws {
        guard (1...200).contains(limit), before == nil || before! > 0, items.count <= limit, items.allSatisfy({ before == nil || $0.sequence < before! }) else { throw ValidationError("存储列表不属于原查询范围") }
    }
}

public struct StorageCleanupPlan: Decodable {
    public let raw: [String: RPCValue]
    public let backupId: String, sha256: String, planSha256: String
    public let retainedBackupId: String?
    public let bytes: Int
    public let checkedAt: Double
    public let eligible: Bool
    public let reasons: [String]
    public let references: [[String: RPCValue]]
    public var parameters: [String: RPCValue] { raw.filter { ["backup_id", "sha256", "plan_sha256", "checked_at"].contains($0.key) } }
    public init(raw: [String: RPCValue]) throws {
        try storageFields(raw, ["schema_version", "backup_id", "sha256", "bytes", "file_identity", "directory_identity", "retained_backup_id", "retained_backup", "references", "reasons", "eligible", "plan_sha256", "checked_at"])
        guard raw["schema_version"] == .int(1), case let .bool(allowed) = raw["eligible"], case let .array(refs) = raw["references"], refs.count <= 10_000 else { throw ValidationError("清理计划版本或引用格式不支持") }
        self.raw = raw; backupId = try storageText(raw["backup_id"], pattern: storageID); sha256 = try storageText(raw["sha256"], pattern: storageHash); planSha256 = try storageText(raw["plan_sha256"], pattern: storageHash)
        bytes = try storageInt(raw["bytes"], minimum: 1, maximum: 1_090_519_040); checkedAt = try storageTime(raw["checked_at"])
        reasons = try storageStrings(raw["reasons"], maximum: 100); eligible = allowed
        retainedBackupId = raw["retained_backup_id"] == .null ? nil : try storageText(raw["retained_backup_id"], pattern: storageID)
        references = try refs.map {
            let ref = try storageObject($0), kind = try storageText(ref["kind"])
            switch kind {
            case "verification_task":
                try storageFields(ref, ["kind", "task_id", "status"]); _ = try storageText(ref["task_id"], pattern: storageID); _ = try storageText(ref["status"])
            case "backup_operation": try storageFields(ref, ["kind", "task_id"]); _ = try storageText(ref["task_id"], pattern: storageID)
            case "recent_download": try storageFields(ref, ["kind", "protected_until"]); _ = try storageTime(ref["protected_until"])
            default: throw ValidationError("清理引用类型当前不支持")
            }
            return ref
        }
        if raw["file_identity"] != .null {
            let file = try storageIdentity(raw["file_identity"], count: 5)
            guard file[2] == bytes else { throw ValidationError("清理文件身份大小不符") }
        }
        if raw["directory_identity"] != .null { _ = try storageIdentity(raw["directory_identity"], count: 2) }
        if raw["retained_backup"] != .null {
            let retained = try storageObject(raw["retained_backup"]); try storageFields(retained, ["backup_id", "sha256", "file_identity"])
            guard retained["backup_id"] == retainedBackupId.map(RPCValue.string) else { throw ValidationError("保留归档身份不一致") }
            _ = try storageText(retained["sha256"], pattern: storageHash); let file = try storageIdentity(retained["file_identity"], count: 5)
            guard file[2] > 0 else { throw ValidationError("保留归档为空") }
        }
        guard eligible == reasons.isEmpty, references.isEmpty || reasons.contains("referenced"), !eligible || (references.isEmpty && retainedBackupId != nil && retainedBackupId != backupId && raw["file_identity"] != .null && raw["directory_identity"] != .null && raw["retained_backup"] != .null) else { throw ValidationError("清理许可与引用或保留证据矛盾") }
        let fixed = raw.filter { !["eligible", "plan_sha256", "checked_at"].contains($0.key) }
        let hash = SHA256.hash(data: Data(try storageCanonical(.object(fixed)).utf8)).map { String(format: "%02x", $0) }.joined()
        guard hash == planSha256 else { throw ValidationError("清理预览指纹未覆盖当前完整证据") }
    }
    public init(from decoder: Decoder) throws { try self.init(raw: storageObject(RPCValue(from: decoder))) }
    public func validate(artifact: StorageArtifact) throws {
        guard backupId == artifact.id, sha256 == artifact.sha256, bytes == artifact.bytes else { throw ValidationError("清理预览不属于所选归档") }
    }
    public static func read(artifact: StorageArtifact, fetch: () async throws -> Self, now: () -> Date = Date.init) async throws -> (plan: Self, requestStartedAt: Date) {
        let started = now()
        let plan = try await fetch()
        try Task.checkCancellation(); try plan.validate(artifact: artifact)
        guard started.timeIntervalSince1970.isFinite, (0...120).contains(now().timeIntervalSince(started)) else { throw ValidationError("读取清理预览已超过确认期限，请重新检查") }
        return (plan, started)
    }
}

public extension ControllerCapabilities {
    var allowsStorageRead: Bool { storage == true && role == "admin" }
    var allowsStorageCleanup: Bool { allowsStorageRead && storageTaskActions?.contains("cleanup_backup") == true }
}
public extension OperationSubmission {
    init(cleanup plan: StorageCleanupPlan, artifact: StorageArtifact, identity: String, controller: NodeConnection, receivedAt: Date, now: Date = Date()) throws {
        try plan.validate(artifact: artifact)
        guard plan.eligible, (0...120).contains(now.timeIntervalSince(receivedAt)) else { throw ValidationError("清理被保护或预览已过期，请重新检查") }
        key = UUID().uuidString; action = .cleanupBackup
        payload = try JSONDecoder().decode([String: RPCValue].self, from: JSONEncoder().encode(plan.parameters))
        self.identity = identity; self.controller = controller; createdAt = now; catalogRevision = nil; runtimePlanVersion = nil; modelPlanVersion = nil
        try validate()
    }
    func validateStoragePreview(_ plan: StorageCleanupPlan) throws {
        guard action == .cleanupBackup, plan.eligible, payload["backup_id"] == .string(plan.backupId), payload["sha256"] == .string(plan.sha256), payload["plan_sha256"] == .string(plan.planSha256) else { throw ValidationError("原清理对象、引用或预览已变化，请处理原请求后重新预览") }
    }
}

func checkStoragePayload(_ payload: [String: RPCValue]) throws {
    try storageFields(payload, ["backup_id", "sha256", "plan_sha256", "checked_at"])
    _ = try storageText(payload["backup_id"], pattern: storageID); _ = try storageText(payload["sha256"], pattern: storageHash); _ = try storageText(payload["plan_sha256"], pattern: storageHash); _ = try storageTime(payload["checked_at"])
}

public struct StorageCleanupOutcome {
    public let backupId: String, sha256: String
    public let removedBytes: Int
    public let reconciled: Bool
    public init(task: ManagedTask, checkpoints: [String: RPCValue]) throws {
        guard task.action == "cleanup_backup", task.status == "succeeded" else { throw ValidationError("清理任务尚未成功") }
        try checkStoragePayload(task.payload)
        let plan = try StorageCleanupPlan(raw: storageObject(checkpoints["storage_intent"])), report = try storageObject(checkpoints["storage_cleanup"])
        try storageFields(report, ["backup_id", "sha256", "removed_bytes", "device_operations", "reconciled", "state"])
        let parameters = try JSONDecoder().decode([String: RPCValue].self, from: JSONEncoder().encode(plan.parameters))
        guard plan.eligible, parameters == task.payload, report["backup_id"] == .string(plan.backupId), report["sha256"] == .string(plan.sha256), report["removed_bytes"] == .int(plan.bytes), report["device_operations"] == .bool(false), report["state"] == .string("removed"), case let .bool(recovered) = report["reconciled"] else { throw ValidationError("清理报告不属于原意图或原归档") }
        backupId = plan.backupId; sha256 = plan.sha256; removedBytes = plan.bytes; reconciled = recovered
    }
}
