import Foundation
import CryptoKit
import Darwin

private func diagnosticAuditHash(_ value: String, count: Int = 64) -> Bool { value.range(of: "^[0-9a-f]{\(count)}$", options: .regularExpression) != nil }
private func diagnosticAuditTime(_ value: Double) -> Bool { value.isFinite && (0...253402300799).contains(value) }
private func diagnosticAuditEncoder() -> JSONEncoder { let value = JSONEncoder(); value.outputFormatting = [.sortedKeys]; return value }
private struct DiagnosticAuditField: CodingKey {
    let stringValue: String
    let intValue: Int? = nil
    init?(stringValue: String) { self.stringValue = stringValue }
    init?(intValue: Int) { return nil }
}
private func diagnosticAuditFields(_ decoder: Decoder, required: Set<String>, optional: Set<String> = []) throws {
    let keys = Set(try decoder.container(keyedBy: DiagnosticAuditField.self).allKeys.map(\.stringValue))
    guard required.isSubset(of: keys), keys.isSubset(of: required.union(optional)) else { throw ValidationError("本机诊断审计字段缺失或不支持，未覆盖原记录") }
}

public struct DiagnosticLocalReference: Equatable {
    public let scopeKey: String
    public let taskId: String
    public let packageSha256: String
    public init(controller: NodeConnection, identity: String, taskId: String, packageSha256: String) throws {
        guard diagnosticAuditHash(taskId, count: 32), diagnosticAuditHash(packageSha256) else { throw ValidationError("本机诊断原任务或包摘要无效") }
        scopeKey = try Self.scope(controller: controller, identity: identity)
        self.taskId = taskId; self.packageSha256 = packageSha256
    }
    public static func scope(controller: NodeConnection, identity: String) throws -> String {
        try controller.validate()
        guard !identity.isEmpty, identity.unicodeScalars.count <= 200, !identity.unicodeScalars.contains(where: { $0.value < 32 }) else { throw ValidationError("本机诊断原连接或身份无效") }
        let values = ["id": controller.id, "host": controller.host.lowercased(), "user": controller.user, "alias": controller.sshAlias,
                      "port": String(controller.sshPort), "identity_file": controller.identityFile, "python": controller.python,
                      "ssh_config": controller.sshConfigFile ?? "", "identity": identity]
        return SHA256.hash(data: try diagnosticAuditEncoder().encode(values)).map { String(format: "%02x", $0) }.joined()
    }
}

public enum DiagnosticLocalAuditOperation: String, Codable {
    case previewPrepared, exportIntent, exportSaved, exportWriteFailed, exportCancelled
    public var title: String {
        switch self {
        case .previewPrepared: return "预览已生成"
        case .exportIntent: return "已记录导出意图"
        case .exportSaved: return "导出已保存并核对"
        case .exportWriteFailed: return "文件写入未确认"
        case .exportCancelled: return "写入前已取消"
        }
    }
    fileprivate var terminal: Bool { [.exportSaved, .exportWriteFailed, .exportCancelled].contains(self) }
}
public enum DiagnosticExportDisposition: String {
    case saved, writeFailed, cancelledBeforeWrite
    fileprivate var operation: DiagnosticLocalAuditOperation {
        switch self { case .saved: return .exportSaved; case .writeFailed: return .exportWriteFailed; case .cancelledBeforeWrite: return .exportCancelled }
    }
}

public struct DiagnosticLocalAuditEntry: Codable, Equatable, Identifiable {
    public let id: String
    public let seq: Int
    public let taskId: String
    public let packageSha256: String
    public let operation: DiagnosticLocalAuditOperation
    public let exportId: String?
    public let at: Double
    private enum CodingKeys: String, CodingKey { case id, seq, taskId, packageSha256, operation, exportId, at }
    fileprivate init(reference: DiagnosticLocalReference, seq: Int, operation: DiagnosticLocalAuditOperation, exportId: String?, at: Double, id: String = UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()) {
        self.id = id; self.seq = seq; taskId = reference.taskId; packageSha256 = reference.packageSha256
        self.operation = operation; self.exportId = exportId; self.at = at
    }
    public init(from decoder: Decoder) throws {
        try diagnosticAuditFields(decoder, required: ["id", "seq", "taskId", "packageSha256", "operation", "at"], optional: ["exportId"])
        let values = try decoder.container(keyedBy: CodingKeys.self)
        id = try values.decode(String.self, forKey: .id); seq = try values.decode(Int.self, forKey: .seq)
        taskId = try values.decode(String.self, forKey: .taskId); packageSha256 = try values.decode(String.self, forKey: .packageSha256)
        operation = try values.decode(DiagnosticLocalAuditOperation.self, forKey: .operation)
        exportId = try values.decodeIfPresent(String.self, forKey: .exportId); at = try values.decode(Double.self, forKey: .at)
    }
}

public struct DiagnosticExportIntent: Equatable {
    public let id: String
    public let reference: DiagnosticLocalReference
    fileprivate init(id: String, reference: DiagnosticLocalReference) { self.id = id; self.reference = reference }
}

public struct DiagnosticLocalAuditLedger: Codable, Equatable {
    private var schemaVersion = 1
    public let scopeKey: String
    private var highWatermark = 0
    public private(set) var entries: [DiagnosticLocalAuditEntry] = []
    private enum CodingKeys: String, CodingKey { case schemaVersion, scopeKey, highWatermark, entries }
    fileprivate init(scopeKey: String) { self.scopeKey = scopeKey }
    public init(from decoder: Decoder) throws {
        try diagnosticAuditFields(decoder, required: ["schemaVersion", "scopeKey", "highWatermark", "entries"])
        let values = try decoder.container(keyedBy: CodingKeys.self)
        schemaVersion = try values.decode(Int.self, forKey: .schemaVersion); scopeKey = try values.decode(String.self, forKey: .scopeKey)
        highWatermark = try values.decode(Int.self, forKey: .highWatermark); entries = try values.decode([DiagnosticLocalAuditEntry].self, forKey: .entries)
        try validate()
    }
    public var unconfirmedExports: [DiagnosticLocalAuditEntry] {
        let completed = Set(entries.filter { $0.operation.terminal }.compactMap(\.exportId))
        return entries.filter { $0.operation == .exportIntent && !completed.contains($0.id) }
    }
    fileprivate func validate() throws {
        guard schemaVersion == 1, diagnosticAuditHash(scopeKey), highWatermark >= 0, entries.count <= 4096,
              Set(entries.map(\.id)).count == entries.count, zip(entries, entries.dropFirst()).allSatisfy({ $0.seq < $1.seq }) else { throw ValidationError("本机诊断审计版本、范围或顺序无效，未覆盖原记录") }
        var previews: Set<String> = [], intents: [String: DiagnosticLocalAuditEntry] = [:], completed: Set<String> = []
        for entry in entries {
            guard diagnosticAuditHash(entry.id, count: 32), entry.seq > 0, entry.seq <= highWatermark,
                  diagnosticAuditHash(entry.taskId, count: 32), diagnosticAuditHash(entry.packageSha256), diagnosticAuditTime(entry.at) else { throw ValidationError("本机诊断审计引用或时间无效") }
            let key = entry.taskId + ":" + entry.packageSha256
            switch entry.operation {
            case .previewPrepared:
                guard entry.exportId == nil else { throw ValidationError("预览不应包含导出引用") }; previews.insert(key)
            case .exportIntent:
                guard entry.exportId == entry.id, previews.contains(key) else { throw ValidationError("导出缺少原预览") }; intents[entry.id] = entry
            case .exportSaved, .exportWriteFailed, .exportCancelled:
                guard let id = entry.exportId, let original = intents[id], original.taskId == entry.taskId,
                      original.packageSha256 == entry.packageSha256, completed.insert(id).inserted else { throw ValidationError("导出结果缺少原意图或重复冲突") }
            }
        }
    }
    fileprivate mutating func append(_ reference: DiagnosticLocalReference, operation: DiagnosticLocalAuditOperation, exportId: String? = nil, at: Double, id: String = UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()) throws -> DiagnosticLocalAuditEntry {
        let reserved = unconfirmedExports.count + (operation == .exportIntent ? 1 : operation.terminal ? -1 : 0)
        guard reference.scopeKey == scopeKey, diagnosticAuditTime(at), reserved >= 0, entries.count + 1 + reserved <= 4096,
              highWatermark < Int.max else { throw ValidationError("本机诊断审计范围、时间或终态预留容量不允许继续写入") }
        highWatermark += 1
        let entry = DiagnosticLocalAuditEntry(reference: reference, seq: highWatermark, operation: operation, exportId: exportId, at: at, id: id)
        entries.append(entry); try validate(); return entry
    }
}

public struct DiagnosticLocalAuditStore {
    public let directory: URL
    private let synchronizeDirectory: (Int32) -> Int32
    private static let maximumBytes = 4 * 1024 * 1024
    public init(directory: URL, synchronizeDirectory: @escaping (Int32) -> Int32 = Darwin.fsync) throws {
        self.directory = directory; self.synchronizeDirectory = synchronizeDirectory
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        try withLock {}
    }
    public func fileURL(scopeKey: String) -> URL { directory.appendingPathComponent("diagnostic-access-" + scopeKey + ".local.json") }
    private func withLock<T>(_ body: () throws -> T) throws -> T {
        var info = stat()
        guard lstat(directory.path, &info) == 0, info.st_mode & mode_t(S_IFMT) == mode_t(S_IFDIR), info.st_uid == geteuid(), info.st_mode & 0o077 == 0 else { throw ValidationError("本机诊断审计目录须私有且属于当前用户") }
        let fd = open(directory.appendingPathComponent("diagnostic-access.lock").path, O_CREAT | O_RDWR | O_NOFOLLOW, 0o600)
        guard fd >= 0 else { throw ValidationError("本机诊断审计锁无法打开") }; defer { close(fd) }
        guard fstat(fd, &info) == 0, info.st_mode & mode_t(S_IFMT) == mode_t(S_IFREG), info.st_uid == geteuid(), info.st_mode & 0o077 == 0, info.st_nlink == 1,
              flock(fd, LOCK_EX | LOCK_NB) == 0 else { throw ValidationError("本机诊断审计正由其他实例处理或锁身份无效") }
        return try body()
    }
    private func read(_ scopeKey: String) throws -> DiagnosticLocalAuditLedger? {
        guard diagnosticAuditHash(scopeKey) else { throw ValidationError("本机诊断审计范围摘要无效") }
        let path = fileURL(scopeKey: scopeKey).path; var info = stat()
        if lstat(path, &info) != 0 { if errno == ENOENT { return nil }; throw ValidationError("本机诊断审计无法读取") }
        guard info.st_mode & mode_t(S_IFMT) == mode_t(S_IFREG), info.st_uid == geteuid(), info.st_mode & 0o077 == 0, info.st_nlink == 1,
              info.st_size >= 0, info.st_size <= Self.maximumBytes else { throw ValidationError("本机诊断审计文件身份、权限或大小无效") }
        let fd = open(path, O_RDONLY | O_NOFOLLOW); guard fd >= 0 else { throw ValidationError("本机诊断审计文件无法打开") }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true); defer { try? handle.close() }
        var opened = stat()
        guard fstat(fd, &opened) == 0, opened.st_dev == info.st_dev, opened.st_ino == info.st_ino, opened.st_nlink == 1 else { throw ValidationError("本机诊断审计读取期间文件身份变化") }
        let data = try handle.readToEnd() ?? Data(); guard data.count <= Self.maximumBytes else { throw ValidationError("本机诊断审计超过容量") }
        let result = try JSONDecoder().decode(DiagnosticLocalAuditLedger.self, from: data)
        guard result.scopeKey == scopeKey else { throw ValidationError("本机诊断审计不属于原连接与身份") }; return result
    }
    private func write(_ ledger: DiagnosticLocalAuditLedger) throws {
        try ledger.validate(); let data = try diagnosticAuditEncoder().encode(ledger)
        guard data.count <= Self.maximumBytes else { throw ValidationError("本机诊断审计超过容量，请先核对保留策略") }
        let temporary = directory.appendingPathComponent("diagnostic-access-" + UUID().uuidString + ".tmp")
        defer { try? FileManager.default.removeItem(at: temporary) }
        let fd = open(temporary.path, O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW, 0o600)
        guard fd >= 0 else { throw ValidationError("本机诊断审计临时文件无法创建") }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        do { try handle.write(contentsOf: data); try handle.synchronize(); try handle.close() }
        catch { try? handle.close(); throw error }
        guard rename(temporary.path, fileURL(scopeKey: ledger.scopeKey).path) == 0 else { throw ValidationError("本机诊断审计未能替换原文件") }
        let directoryFD = open(directory.path, O_RDONLY); guard directoryFD >= 0 else { throw ValidationError("本机诊断审计目录无法同步") }; defer { close(directoryFD) }
        guard synchronizeDirectory(directoryFD) == 0, try read(ledger.scopeKey) == ledger else { throw ValidationError("本机诊断审计持久回读未确认，原意图可能已保存") }
    }
    public func load(scopeKey: String) throws -> DiagnosticLocalAuditLedger? { try withLock { try read(scopeKey) } }
    public func recordPreview(_ reference: DiagnosticLocalReference, now: Double) throws -> DiagnosticLocalAuditEntry {
        try withLock {
            var ledger = try read(reference.scopeKey) ?? DiagnosticLocalAuditLedger(scopeKey: reference.scopeKey)
            let entry = try ledger.append(reference, operation: .previewPrepared, at: now); try write(ledger); return entry
        }
    }
    public func beginExport(_ reference: DiagnosticLocalReference, now: Double) throws -> DiagnosticExportIntent {
        try withLock {
            guard var ledger = try read(reference.scopeKey) else { throw ValidationError("原本机诊断预览记录缺失，未开始导出") }
            let id = UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
            _ = try ledger.append(reference, operation: .exportIntent, exportId: id, at: now, id: id); try write(ledger)
            return DiagnosticExportIntent(id: id, reference: reference)
        }
    }
    public func finishExport(_ intent: DiagnosticExportIntent, result: DiagnosticExportDisposition, now: Double) throws -> DiagnosticLocalAuditEntry {
        try withLock {
            guard diagnosticAuditTime(now), var ledger = try read(intent.reference.scopeKey),
                  ledger.entries.contains(where: { $0.id == intent.id && $0.operation == .exportIntent && $0.taskId == intent.reference.taskId && $0.packageSha256 == intent.reference.packageSha256 }) else { throw ValidationError("原本机诊断导出意图缺失，未改写历史") }
            if let previous = ledger.entries.first(where: { $0.exportId == intent.id && $0.operation.terminal }) {
                guard previous.operation == result.operation else { throw ValidationError("原本机诊断导出结果已确认且不允许改写") }
                try write(ledger); return previous
            }
            let entry = try ledger.append(intent.reference, operation: result.operation, exportId: intent.id, at: now)
            try write(ledger); return entry
        }
    }
}
