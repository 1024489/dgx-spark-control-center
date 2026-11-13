import Foundation
import CryptoKit

private func backupObject(_ value: RPCValue?) throws -> [String: RPCValue] {
    guard case let .object(raw) = value else { throw ValidationError("备份对象缺失或格式无效") }; return raw
}
private func backupInteger(_ value: RPCValue?, minimum: Int = 1, maximum: Int = Int.max) throws -> Int {
    guard case let .int(n) = value, (minimum...maximum).contains(n) else { throw ValidationError("备份整数或大小无效") }; return n
}
private func backupText(_ value: RPCValue?, pattern: String? = nil) throws -> String {
    guard case let .string(text) = value, !text.isEmpty, text.unicodeScalars.count <= 200,
          !text.unicodeScalars.contains(where: { $0.value < 32 }), pattern == nil || text.range(of: pattern!, options: .regularExpression) != nil else { throw ValidationError("备份文本、编号或摘要无效") }; return text
}
private let backupIDPattern = "^[0-9a-f]{32}$"
private let backupHashPattern = "^[0-9a-f]{64}$"
private func backupTables(_ value: RPCValue?) throws {
    let tables = try backupObject(value)
    guard tables.count <= 512 else { throw ValidationError("备份表清单超限") }
    for (name, value) in tables {
        _ = try backupText(.string(name)); let row = try backupObject(value)
        guard Set(row.keys) == ["rows", "sha256"] else { throw ValidationError("备份表摘要字段无效") }
        _ = try backupInteger(row["rows"], minimum: 0); _ = try backupText(row["sha256"], pattern: backupHashPattern)
    }
}

public struct BackupArtifact: Decodable, Identifiable {
    public let raw: [String: RPCValue]
    public let id: String
    public let sequence: Int
    public let owner: String
    public let sha256: String
    public let bytes: Int
    public let createdAt: Double
    public var verificationPayload: [String: RPCValue] { ["backup_id": .string(id), "sha256": .string(sha256)] }
    public init(raw: [String: RPCValue]) throws {
        guard Set(raw.keys) == ["backup_id", "seq", "owner", "sha256", "bytes", "credentials_included", "contains_private_configuration", "manifest"],
              raw["credentials_included"] == .bool(false), raw["contains_private_configuration"] == .bool(true) else { throw ValidationError("备份元数据不完整或敏感范围未知") }
        self.raw = raw; id = try backupText(raw["backup_id"], pattern: backupIDPattern)
        sha256 = try backupText(raw["sha256"], pattern: backupHashPattern); sequence = try backupInteger(raw["seq"])
        owner = try backupText(raw["owner"]); bytes = try backupInteger(raw["bytes"], maximum: 1_090_519_040)
        let manifest = try backupObject(raw["manifest"])
        guard Set(manifest.keys) == ["format_version", "backup_id", "created_at", "backup_component_version", "source_component", "credentials_included", "files", "tables"],
              manifest["format_version"] == .int(1), manifest["backup_id"] == .string(id), manifest["credentials_included"] == .bool(false) else { throw ValidationError("备份清单版本或身份不符") }
        switch manifest["created_at"] { case let .int(n): createdAt = Double(n); case let .number(n): createdAt = n; default: throw ValidationError("备份时间缺失") }
        guard createdAt.isFinite, (0...253_402_300_799).contains(createdAt) else { throw ValidationError("备份时间无效") }
        _ = try backupText(manifest["backup_component_version"], pattern: "^[0-9]+\\.[0-9]+\\.[0-9]+$")
        if manifest["source_component"] != .null {
            let source = try backupObject(manifest["source_component"])
            guard Set(source.keys) == ["version", "digest"] else { throw ValidationError("备份源组件字段无效") }
            _ = try backupText(source["version"], pattern: "^[0-9]+\\.[0-9]+\\.[0-9]+$")
            if source["digest"] != .null { _ = try backupText(source["digest"], pattern: backupHashPattern) }
        }
        let files = try backupObject(manifest["files"])
        guard files["control.sqlite"] != nil, Set(files.keys).isSubset(of: ["control.sqlite", "configuration/fleet.json", "configuration/control.json", "configuration/known_hosts"]) else { throw ValidationError("备份包含未知路径或缺少管理数据库") }
        for (name, value) in files {
            let file = try backupObject(value)
            guard Set(file.keys) == ["bytes", "sha256"] else { throw ValidationError("备份文件摘要字段无效") }
            _ = try backupInteger(file["bytes"], minimum: 0, maximum: name == "control.sqlite" ? 1_073_741_824 : 2_097_152)
            _ = try backupText(file["sha256"], pattern: backupHashPattern)
        }
        try backupTables(manifest["tables"])
    }
    public init(from decoder: Decoder) throws { try self.init(raw: backupObject(RPCValue(from: decoder))) }
}

public struct BackupPage: Decodable {
    public let items: [BackupArtifact]
    public let nextBefore: Int?
    public init(raw: [String: RPCValue]) throws {
        guard raw["schema_version"] == .int(1), case let .array(values) = raw["items"], values.count <= 200 else { throw ValidationError("备份列表版本或大小不支持") }
        items = try values.map { try BackupArtifact(raw: backupObject($0)) }
        nextBefore = raw["next_before"] == .null ? nil : try backupInteger(raw["next_before"])
        guard zip(items, items.dropFirst()).allSatisfy({ $0.sequence > $1.sequence }), Set(items.map(\.id)).count == items.count,
              nextBefore == nil || nextBefore == items.last?.sequence else { throw ValidationError("备份列表重复、乱序或游标不一致") }
    }
    public init(from decoder: Decoder) throws { try self.init(raw: backupObject(RPCValue(from: decoder))) }
    public func validate(limit: Int, before: Int?) throws {
        guard (1...200).contains(limit), before == nil || before! > 0, items.count <= limit, items.allSatisfy({ before == nil || $0.sequence < before! }) else { throw ValidationError("备份列表不属于原查询范围") }
    }
}

public struct BackupChunk: Decodable {
    private let raw: [String: RPCValue]
    public init(raw: [String: RPCValue]) throws {
        guard Set(raw.keys) == ["backup_id", "sha256", "offset", "bytes", "total_bytes", "eof", "data_base64", "chunk_sha256"] else { throw ValidationError("备份分片字段缺失或不支持") }; self.raw = raw
    }
    public init(from decoder: Decoder) throws { try self.init(raw: backupObject(RPCValue(from: decoder))) }
    public func validatedData(for artifact: BackupArtifact, offset: Int, requestedLength: Int) throws -> Data {
        guard (1...65_536).contains(requestedLength), (0...artifact.bytes).contains(offset),
              raw["backup_id"] == .string(artifact.id), raw["sha256"] == .string(artifact.sha256), raw["offset"] == .int(offset), raw["total_bytes"] == .int(artifact.bytes),
              case let .string(base64)? = raw["data_base64"], base64.utf8.count <= 87_384, let data = Data(base64Encoded: base64),
              data.count == min(requestedLength, artifact.bytes-offset), raw["bytes"] == .int(data.count), raw["eof"] == .bool(offset+data.count == artifact.bytes),
              raw["chunk_sha256"] == .string(SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()) else { throw ValidationError("备份分片身份、范围、编码或摘要不符") }
        return data
    }
}

public extension ControllerCapabilities {
    func allowsBackup(_ action: ManagedOperation) -> Bool { action.isBackupOperation && backups == true && role == "admin" && backupTaskActions?.contains(action.rawValue) == true }
    var allowsBackupDownload: Bool { backups == true && role == "admin" && backupDownload == true && backupChunkBytes == 65_536 }
}
public extension OperationSubmission {
    func validateCurrentBackup(_ artifact: BackupArtifact) throws {
        guard action == .verifyBackup, payload == artifact.verificationPayload else { throw ValidationError("原备份编号或摘要已变化，请重新选择核验") }
    }
}

public struct BackupTaskOutcome {
    public let artifact: BackupArtifact?
    public let backupId: String
    public let sha256: String
    public let restoreId: String?
    public init(task: ManagedTask, checkpoints: [String: RPCValue]) throws {
        guard task.status == "succeeded" else { throw ValidationError("备份任务尚未成功，不能确认结果") }
        if task.action == "create_backup" {
            let result = try backupObject(checkpoints["backup"])
            guard task.payload.isEmpty, Set(result.keys) == ["operation", "artifact"], result["operation"] == .string(task.action) else { throw ValidationError("备份任务结果不匹配") }
            let saved = try BackupArtifact(raw: backupObject(result["artifact"]))
            guard saved.id == task.id, saved.owner == task.actor else { throw ValidationError("备份产物不属于原任务或创建者") }
            artifact = saved; backupId = saved.id; sha256 = saved.sha256; restoreId = nil
        } else {
            let report = try backupObject(checkpoints["backup_verification"])
            guard task.action == "verify_backup", Set(task.payload.keys) == ["backup_id", "sha256"],
                  Set(report.keys) == ["verified", "backup_id", "sha256", "tables", "services_restored", "restore_id"],
                  report["verified"] == .bool(true), report["services_restored"] == .bool(false), report["restore_id"] == .string(task.id),
                  report["backup_id"] == task.payload["backup_id"], report["sha256"] == task.payload["sha256"] else { throw ValidationError("离线核验结果与原包或恢复任务不一致") }
            backupId = try backupText(report["backup_id"], pattern: backupIDPattern); sha256 = try backupText(report["sha256"], pattern: backupHashPattern)
            _ = try backupText(report["restore_id"], pattern: backupIDPattern); try backupTables(report["tables"])
            artifact = nil; restoreId = task.id
        }
    }
}

public struct BackupTransferScope: Equatable {
    public let controller: NodeConnection
    public let identity: String
    public let generation: UUID
    public init(controller: NodeConnection, identity: String, generation: UUID) {
        self.controller = controller; self.identity = identity; self.generation = generation
    }
    public func matches(controller: NodeConnection?, identity: String?, generation: UUID) -> Bool {
        self.controller == controller && self.identity == identity && self.generation == generation
    }
}
