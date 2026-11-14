import Foundation
import Darwin

public struct ModeSubmission: Codable, Identifiable, Equatable {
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
        sameController(controller, current)
    }

    public func validateAccepted(_ task: ManagedTask) throws {
        guard task.action == "apply_mode", task.idemKey == key, task.payload == payload else {
            throw ValidationError("返回任务与原提交不匹配，已保留待确认记录")
        }
    }
}

public struct SubmissionJournal {
    private static let maximumRecordBytes = 2*1024*1024
    public let directory: URL
    private let syncDirectoryDescriptor: (Int32) -> Int32
    public var fileURL: URL { directory.appendingPathComponent("pending-mode.local.json") }
    public init(directory: URL, syncDirectoryDescriptor: @escaping (Int32) -> Int32 = Darwin.fsync) {
        self.directory = directory; self.syncDirectoryDescriptor = syncDirectoryDescriptor
    }

    private func withLock<T>(_ body: () throws -> T) throws -> T {
        var info = stat()
        guard lstat(directory.path, &info) == 0, (info.st_mode & mode_t(S_IFMT)) == mode_t(S_IFDIR),
              info.st_uid == geteuid(), info.st_mode & 0o077 == 0 else { throw ValidationError("提交记录目录必须私有且归当前用户所有") }
        let descriptor = open(directory.appendingPathComponent("pending-mode.lock").path, O_CREAT | O_RDWR | O_NOFOLLOW, 0o600)
        guard descriptor >= 0 else { throw ValidationError("提交记录锁无法打开") }
        defer { close(descriptor) }
        guard fstat(descriptor, &info) == 0, (info.st_mode & mode_t(S_IFMT)) == mode_t(S_IFREG), info.st_uid == geteuid(),
              info.st_mode & 0o077 == 0, info.st_nlink == 1 else { throw ValidationError("提交记录锁身份或权限无效") }
        guard flock(descriptor, LOCK_EX | LOCK_NB) == 0 else { throw ValidationError("另一应用实例正在处理提交记录，请稍后重试") }
        return try body()
    }

    private func loadUnlocked() throws -> PendingSubmission? {
        var info = stat()
        if lstat(fileURL.path, &info) != 0 {
            if errno == ENOENT { return nil }
            throw ValidationError("提交记录无法读取，不能视为空记录")
        }
        guard (info.st_mode & mode_t(S_IFMT)) == mode_t(S_IFREG), info.st_uid == geteuid(), info.st_mode & 0o077 == 0,
              info.st_size >= 0, info.st_size <= Self.maximumRecordBytes else { throw ValidationError("提交记录身份、权限或大小无效") }
        let submission = try JSONDecoder().decode(PendingSubmission.self, from: Data(contentsOf: fileURL))
        try submission.validate(); return submission
    }

    private var recoveryDraftURL: URL { directory.appendingPathComponent("pending-recovery-draft.local.json") }
    private var completionURL: URL { directory.appendingPathComponent("pending-completion.local.json") }
    private var connectionURL: URL { directory.appendingPathComponent("connections.local.json") }

    private func loadConnectionsUnlocked() throws -> ConnectionConfig? {
        var info = stat()
        if lstat(connectionURL.path, &info) != 0 {
            if errno == ENOENT { return nil }
            throw ValidationError("连接配置无法读取")
        }
        guard (info.st_mode & mode_t(S_IFMT)) == mode_t(S_IFREG), info.st_uid == geteuid(), info.st_mode & 0o077 == 0,
              info.st_nlink == 1, info.st_size > 0, info.st_size <= 1_048_576 else { throw ValidationError("连接配置身份、权限或大小无效") }
        return try ConnectionConfig.decode(Data(contentsOf: connectionURL))
    }

    public func loadConnections() throws -> ConnectionConfig? { try withLock { try loadConnectionsUnlocked() } }

    public func updateConnections(_ proposed: ConnectionConfig, replacing expected: ConnectionConfig) throws {
        let encoded = try proposed.encoded()
        guard encoded.count <= 1_048_576 else { throw ValidationError("连接配置超过大小上限") }
        try withLock {
            let pending = try loadUnlocked()
            try proposed.validate(preserving: pending?.controller)
            try proposed.validate(preserving: loadRecoveryDraftUnlocked()?.controller)
            try proposed.validate(preserving: loadCompletionUnlocked()?.controller)
            let actual = try loadConnectionsUnlocked()
            if actual == proposed {
                try syncFile(connectionURL); try syncDirectory()
                return
            }
            guard (actual ?? ConnectionConfig()) == expected else { throw ValidationError("本机连接登记已被其他窗口修改，请重新载入后再编辑") }
            let temporary = directory.appendingPathComponent("connections-" + UUID().uuidString + ".tmp")
            defer { try? FileManager.default.removeItem(at: temporary) }
            try encoded.write(to: temporary, options: .atomic)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: temporary.path)
            try syncFile(temporary)
            guard rename(temporary.path, connectionURL.path) == 0 else { throw ValidationError("连接配置原子保存未确认") }
            try syncDirectory()
        }
    }

    private func syncDirectory() throws {
        let descriptor = open(directory.path, O_RDONLY | O_DIRECTORY)
        guard descriptor >= 0 else { throw ValidationError("提交记录目录无法同步") }
        defer { close(descriptor) }
        guard syncDirectoryDescriptor(descriptor) == 0 else { throw ValidationError("提交记录目录同步未确认") }
    }

    private func syncFile(_ url: URL) throws {
        let handle = try FileHandle(forWritingTo: url)
        do { try handle.synchronize(); try handle.close() } catch { try? handle.close(); throw error }
    }

    private func loadRecoveryDraftUnlocked() throws -> RecoveryDraftRequest? {
        var info = stat()
        if lstat(recoveryDraftURL.path, &info) != 0 {
            if errno == ENOENT { return nil }
            throw ValidationError("恢复草案待确认记录无法读取")
        }
        guard (info.st_mode & mode_t(S_IFMT)) == mode_t(S_IFREG), info.st_uid == geteuid(), info.st_mode & 0o077 == 0,
              info.st_nlink == 1, info.st_size > 0, info.st_size <= Self.maximumRecordBytes else { throw ValidationError("恢复草案记录身份、权限或大小无效") }
        let value = try JSONDecoder().decode(RecoveryDraftRequest.self, from: Data(contentsOf: recoveryDraftURL))
        try value.validate(); return value
    }

    public func loadRecoveryDraft() throws -> RecoveryDraftRequest? { try withLock { try loadRecoveryDraftUnlocked() } }

    public func saveRecoveryDraft(_ request: RecoveryDraftRequest) throws {
        try request.validate(); let encoded = try JSONEncoder().encode(request)
        guard encoded.count <= Self.maximumRecordBytes else { throw ValidationError("恢复草案请求超过可保存大小") }
        try withLock {
            if let existing = try loadRecoveryDraftUnlocked() {
                guard existing == request else { throw ValidationError("已有恢复草案待确认，请先查询原请求") }
                try syncFile(recoveryDraftURL); try syncDirectory(); return
            }
            if let config = try loadConnectionsUnlocked() { try config.validate(preserving: request.controller) }
            let temporary = directory.appendingPathComponent("pending-recovery-draft-" + UUID().uuidString + ".tmp")
            defer { try? FileManager.default.removeItem(at: temporary) }
            try encoded.write(to: temporary, options: .atomic)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: temporary.path)
            try syncFile(temporary)
            guard rename(temporary.path, recoveryDraftURL.path) == 0 else { throw ValidationError("恢复草案请求保存未确认") }
            try syncDirectory()
        }
    }

    public func confirmRecoveryDraftDurable(_ expected: RecoveryDraftRequest) throws {
        try withLock {
            guard try loadRecoveryDraftUnlocked() == expected else { throw ValidationError("原恢复草案请求已变化") }
            try syncFile(recoveryDraftURL); try syncDirectory()
        }
    }

    public func clearRecoveryDraft(_ expected: RecoveryDraftRequest) throws {
        try withLock {
            guard let current = try loadRecoveryDraftUnlocked() else { try syncDirectory(); return }
            guard current == expected else { throw ValidationError("不能清除其他恢复草案请求") }
            try FileManager.default.removeItem(at: recoveryDraftURL); try syncDirectory()
        }
    }

    private func loadCompletionUnlocked() throws -> MaintenanceCompletionRequest? {
        var info = stat()
        if lstat(completionURL.path, &info) != 0 {
            if errno == ENOENT { return nil }
            throw ValidationError("原收尾待确认记录无法读取")
        }
        guard (info.st_mode & mode_t(S_IFMT)) == mode_t(S_IFREG), info.st_uid == geteuid(), info.st_mode & 0o077 == 0,
              info.st_nlink == 1, info.st_size > 0, info.st_size <= Self.maximumRecordBytes else { throw ValidationError("原收尾记录身份、权限或大小无效") }
        let value = try JSONDecoder().decode(MaintenanceCompletionRequest.self, from: Data(contentsOf: completionURL))
        try value.validate(); return value
    }
    public func loadCompletion() throws -> MaintenanceCompletionRequest? { try withLock { try loadCompletionUnlocked() } }
    public func saveCompletion(_ request: MaintenanceCompletionRequest) throws {
        try request.validate(); let encoded = try JSONEncoder().encode(request)
        guard encoded.count <= Self.maximumRecordBytes else { throw ValidationError("原收尾请求超过可保存大小") }
        try withLock {
            if let existing = try loadCompletionUnlocked() {
                guard existing == request else { throw ValidationError("已有原收尾待确认，请先查询原请求") }
                try syncFile(completionURL); try syncDirectory(); return
            }
            if let config = try loadConnectionsUnlocked() { try config.validate(preserving: request.controller) }
            let temporary = directory.appendingPathComponent("pending-completion-" + UUID().uuidString + ".tmp")
            defer { try? FileManager.default.removeItem(at: temporary) }
            try encoded.write(to: temporary, options: .atomic)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: temporary.path)
            try syncFile(temporary)
            guard rename(temporary.path, completionURL.path) == 0 else { throw ValidationError("原收尾请求保存未确认") }
            try syncDirectory()
        }
    }
    public func confirmCompletionDurable(_ expected: MaintenanceCompletionRequest) throws {
        try withLock {
            guard try loadCompletionUnlocked() == expected else { throw ValidationError("原收尾请求已变化，不能发送") }
            try syncFile(completionURL); try syncDirectory()
        }
    }
    public func replaceCompletion(_ request: MaintenanceCompletionRequest, replacing old: MaintenanceCompletionRequest, receipt: MaintenanceCompletionReceipt, now: Date = Date()) throws {
        try request.validate(); try old.validate()
        guard receipt.matches(old), receipt.state == "accepted", let oldID = receipt.requestID, request.replaceRequestID == oldID,
              let oldKey = request.replacedKey, oldKey.utf8.elementsEqual(old.key.utf8), request.replacedPreviewID == old.previewID,
              request.replacedPlanSHA == old.planSHA, request.replacedPreviewExpiresAt == old.previewExpiresAt,
              request.taskID == old.taskID, request.nodeID == old.nodeID, request.originalPlanSHA == old.originalPlanSHA,
              request.identity.utf8.elementsEqual(old.identity.utf8), request.matchesController(old.controller),
              now.timeIntervalSince1970.isFinite, now.timeIntervalSince1970 > old.previewExpiresAt, now.timeIntervalSince1970 >= request.createdAt.timeIntervalSince1970 - 5, now.timeIntervalSince1970 <= request.previewExpiresAt else { throw ValidationError("原收尾尚未过期、未确认或替换来源不一致") }
        let encoded = try JSONEncoder().encode(request)
        guard encoded.count <= Self.maximumRecordBytes else { throw ValidationError("替换收尾请求超过可保存大小") }
        try withLock {
            let current = try loadCompletionUnlocked()
            if current == request { try syncFile(completionURL); try syncDirectory(); return }
            guard current == old else { throw ValidationError("原收尾记录已变化，不能替换") }
            if let config = try loadConnectionsUnlocked() { try config.validate(preserving: request.controller) }
            let temporary = directory.appendingPathComponent("pending-completion-" + UUID().uuidString + ".tmp")
            defer { try? FileManager.default.removeItem(at: temporary) }
            try encoded.write(to: temporary, options: .atomic)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: temporary.path)
            try syncFile(temporary)
            guard rename(temporary.path, completionURL.path) == 0 else { throw ValidationError("替换收尾记录保存未确认") }
            try syncDirectory()
        }
    }
    public func clearCompletion(_ expected: MaintenanceCompletionRequest, receipt: MaintenanceCompletionReceipt) throws {
        guard receipt.matches(expected), receipt.state == "confirmed", receipt.requestID != nil else { throw ValidationError("原收尾尚未核对完成，不能清除请求") }
        try withLock {
            guard let current = try loadCompletionUnlocked() else { try syncDirectory(); return }
            guard current == expected else { throw ValidationError("不能清除其他原收尾请求") }
            try FileManager.default.removeItem(at: completionURL); try syncDirectory()
        }
    }
    public func finishCompletionWithdrawal(_ expected: MaintenanceCompletionRequest, receipt: MaintenanceCompletionWithdrawal) throws {
        guard receipt.matches(expected), receipt.withdrawn else { throw ValidationError("原收尾尚未取得撤回屏障") }
        let previous = try expected.previousRequest(), encoded = try previous.map { try JSONEncoder().encode($0) }
        try withLock {
            let saved = try loadCompletionUnlocked()
            if let previous, saved == previous { try syncFile(completionURL); try syncDirectory(); return }
            if saved == nil && previous == nil { try syncDirectory(); return }
            guard saved == expected else { throw ValidationError("原收尾记录已变化，不能完成撤回") }
            if let encoded {
                let temporary = directory.appendingPathComponent("pending-completion-" + UUID().uuidString + ".tmp")
                defer { try? FileManager.default.removeItem(at: temporary) }
                try encoded.write(to: temporary, options: .atomic)
                try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: temporary.path)
                try syncFile(temporary)
                guard rename(temporary.path, completionURL.path) == 0 else { throw ValidationError("原收尾恢复记录保存未确认") }
            } else { try FileManager.default.removeItem(at: completionURL) }
            try syncDirectory()
        }
    }

    public func loadPending() throws -> PendingSubmission? { try withLock { try loadUnlocked() } }
    public func loadPending(expected: PendingSubmission) throws -> PendingSubmission {
        try withLock {
            guard let actual = try loadUnlocked(), actual == expected else { throw ValidationError("原持久提交记录缺失或不匹配，不能用其他回执替代") }
            return actual
        }
    }
    public func load() throws -> ModeSubmission? {
        try withLock {
            guard let pending = try loadUnlocked() else { return nil }
            guard case .legacyMode(let mode) = pending else { throw ValidationError("记录已使用统一提交格式，请使用当前版本处理") }
            return mode
        }
    }

    public func save(_ submission: ModeSubmission) throws {
        try savePending(.legacyMode(submission))
    }
    public func saveOperation(_ submission: OperationSubmission) throws { try savePending(.operation(submission)) }

    public func confirmPendingDurable(_ expected: PendingSubmission) throws {
        try withLock {
            guard let current = try loadUnlocked(), current == expected else { throw ValidationError("原提交记录已变化，未确认发送") }
            try syncFile(fileURL); try syncDirectory()
        }
    }

    private func savePending(_ submission: PendingSubmission) throws {
        try submission.validate()
        let method = submission.action.recoveryNamespace.map { $0 + ".recover" } ?? "tasks.submit"
        let withdrawal = submission.action.recoveryNamespace.map { $0 + ".recovery.withdraw" } ?? "tasks.withdraw"
        for method in [method, withdrawal] {
            _ = try RPCCodec.request(id: UUID().uuidString, method: method, params: submission.parameters)
        }
        let encoded = try JSONEncoder().encode(submission)
        guard encoded.count <= Self.maximumRecordBytes else { throw ValidationError("提交记录超过可恢复大小，未保存或发送请求") }
        try withLock {
            if let existing = try loadUnlocked() {
                guard existing == submission else { throw ValidationError("已有操作提交待确认，不能创建新的提交") }
                try syncFile(fileURL); try syncDirectory()
                return
            }
            if let config = try loadConnectionsUnlocked() { try config.validate(preserving: submission.controller) }
            let temporary = directory.appendingPathComponent("pending-mode-" + UUID().uuidString + ".tmp")
            defer { try? FileManager.default.removeItem(at: temporary) }
            try encoded.write(to: temporary, options: .atomic)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: temporary.path)
            try syncFile(temporary)
            guard rename(temporary.path, fileURL.path) == 0 else { throw ValidationError("提交记录原子保存未确认") }
            try syncDirectory()
        }
    }

    public func clear(key: String) throws {
        try withLock {
            guard let existing = try loadUnlocked() else { return }
            guard case .legacyMode = existing else { throw ValidationError("统一提交记录须核对完整原请求后清除") }
            guard existing.key == key else { throw ValidationError("提交记录已变化，不能清除另一请求") }
            try FileManager.default.removeItem(at: fileURL); try syncDirectory()
        }
    }

    public func clearPending(_ submission: PendingSubmission) throws {
        try withLock {
            guard let existing = try loadUnlocked() else { return }
            guard existing == submission else { throw ValidationError("提交记录已变化，不能清除另一请求") }
            try FileManager.default.removeItem(at: fileURL); try syncDirectory()
        }
    }
}
