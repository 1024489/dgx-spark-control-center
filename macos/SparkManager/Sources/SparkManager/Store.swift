import Foundation
import SwiftUI
import Combine
import AppKit
import SparkCore

struct NodeReading: Identifiable {
    let id: String
    var sample: DeviceSample?
    var receivedAt: Date?
    var cpuPercent: Double?
    var networkRates: [String: NetworkRate] = [:]
    var error: String?
    func health(at date: Date) -> SampleHealth {
        SampleHealth.resources(online: sample?.online == true && error == nil, sampledAt: sample?.resources.sampledAt, receivedAt: receivedAt?.timeIntervalSince1970, now: date.timeIntervalSince1970)
    }
}

@MainActor
final class AppStore: ObservableObject {
    @Published var config = ConnectionConfig()
    @Published var page = "运行总览" { didSet { searchSelection = nil } }
    @Published var searchPresented = false
    @Published private(set) var searchSelection: SearchDocument?
    @Published private(set) var samplingStates: [String: SamplingState] = [:]
    @Published var readings: [String: NodeReading] = [:]
    @Published private(set) var menuBarFreshCount = 0
    @Published var refreshing = false
    @Published private(set) var resourceHistoryRevision = 0
    @Published private(set) var resourceHistoryError: String?
    @Published private(set) var resourceHistoryNotice: String?
    @Published var message: String?
    @Published var capabilities: ControllerCapabilities?
    @Published var modes: [ModeRevision] = []
    @Published var tasks: [ManagedTask] = []
    @Published var serviceCatalog: ServiceCatalog?
    @Published private(set) var modelInventory: ModelInventorySnapshot?
    @Published private(set) var inventoryRefreshing = false
    @Published private(set) var inventoryError: String?
    @Published private(set) var recipes: [ModelRecipe] = []
    @Published private(set) var recipesRefreshing = false
    @Published private(set) var recipesError: String?
    @Published private(set) var recipesReceivedAt: Date?
    @Published var controlError: String?
    @Published var controlRefreshing = false
    @Published private(set) var pendingSubmission: PendingSubmission?
    @Published private(set) var submissionInFlight = false
    @Published private(set) var submissionStorageError: String?
    @Published private(set) var lastInspection: InspectionReference?
    @Published var submissionNotice: String?
    @Published private(set) var pendingRecoveryDraft: RecoveryDraftRequest?
    @Published private(set) var pendingCompletion: MaintenanceCompletionRequest?
    @Published private(set) var completionStorageError: String?
    @Published private(set) var completionInFlight = false
    @Published private(set) var completionReceipt: MaintenanceCompletionReceipt?
    @Published var completionNotice: String?
    private(set) var completionNoticeTask: String?
    private(set) var completionNoticeNode: String?
    private(set) var completionNoticeIdentity: String?
    private(set) var completionNoticeController: NodeConnection?
    @Published private(set) var recoveryDraftStorageError: String?
    @Published private(set) var recoveryDraftInFlight = false
    @Published var recoveryDraftNotice: String?
    private(set) var recoveryDraftNoticeTask: String?
    private(set) var recoveryDraftNoticeController: NodeConnection?
    private(set) var recoveryDraftNoticeIdentity: String?
    @Published private(set) var controlGeneration = UUID()
    var openManagementWindow: (() -> Void)?
    private let directory: URL
    lazy var alertNotifications = AlertNotificationController(store: self, directory: directory.appendingPathComponent("alert-notifications"))
    private(set) var diagnosticAudit: DiagnosticLocalAuditStore?
    @Published private(set) var diagnosticAuditError: String?
    private let diagnosticWork = AlertNotificationWork()
    private let backupWork = AlertNotificationWork()
    @Published private(set) var backupScope: BackupTransferScope?
    var backupTransferIsCurrent: Bool { backupScope?.matches(controller: try? management().node, identity: capabilities?.identity, generation: controlGeneration) == true }
    @Published private(set) var backupDownloading = false
    @Published private(set) var backupProgress = 0.0
    @Published private(set) var backupNotice: String?
    @Published private(set) var backupSavedURL: URL?
    private var resourceCache: ResourceHistoryStore?
    private var resourceWrites = ResourceWriteBuffer()
    private var resourceWriter: Task<Void, Never>?
    private var samplingSchedule = SamplingSchedule()
    private var samplingTasks: [UUID: Task<Void, Never>] = [:]
    private var resourceMonitor: Task<Void, Never>?
    private var controlMonitor: Task<Void, Never>?
    private var monitoringStarted = false
    private var samplingProgram: String?
    var connectionURL: URL { directory.appendingPathComponent("connections.local.json") }
    private var submissionJournal: SubmissionJournal { SubmissionJournal(directory: directory) }

    nonisolated static var defaultDirectory: URL { FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0].appendingPathComponent("SparkManager", isDirectory: true) }
    var isAcceptanceWorkspace: Bool { directory != Self.defaultDirectory }
    init(directory: URL = AppStore.defaultDirectory) {
        self.directory = directory
        do {
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            config = try submissionJournal.loadConnections() ?? ConnectionConfig()
        } catch { message = "连接配置未能读取：" + error.localizedDescription }
        do { resourceCache = try ResourceHistoryStore(directory: directory.appendingPathComponent("resource-cache")) }
        catch { resourceHistoryError = error.localizedDescription }
        do { diagnosticAudit = try DiagnosticLocalAuditStore(directory: directory.appendingPathComponent("diagnostic-access")) }
        catch { diagnosticAuditError = error.localizedDescription }
        reloadPendingSubmission()
        reloadRecoveryDraft()
        reloadCompletion()
        do { try samplingSchedule.synchronize(config.nodes) }
        catch { message = error.localizedDescription }
    }

    func save(_ proposed: ConnectionConfig) throws {
        guard !submissionInFlight && !recoveryDraftInFlight else { throw ValidationError("正在发送原操作，请等待回执后再修改连接登记") }
        do { try submissionJournal.updateConnections(proposed, replacing: config) }
        catch { reloadPendingSubmission(); throw error }
        try applyConnections(proposed)
        reloadPendingSubmission()
    }

    func reloadConnections() {
        guard !submissionInFlight && !recoveryDraftInFlight else { message = "正在发送原操作，请等待回执后重新载入连接"; return }
        do { try applyConnections(submissionJournal.loadConnections() ?? ConnectionConfig()); reloadPendingSubmission() }
        catch { message = "连接登记重新载入未完成：" + error.localizedDescription }
    }

    private func applyConnections(_ proposed: ConnectionConfig) throws {
        var updatedSchedule = samplingSchedule
        try updatedSchedule.synchronize(proposed.nodes)
        let unchanged = proposed.unchangedNodeIDs(comparedTo: config)
        let previousController = config.nodes.first { $0.id == config.controllerNodeId }
        let nextController = proposed.nodes.first { $0.id == proposed.controllerNodeId }
        if previousController != nextController {
            searchSelection = nil
            controlGeneration = UUID(); capabilities = nil; modes = []; tasks = []; serviceCatalog = nil; controlError = nil
            lastInspection = nil
            backupSavedURL = nil; backupNotice = nil; backupProgress = 0
            alertNotifications.invalidate()
            modelInventory = nil; inventoryRefreshing = false; inventoryError = nil
            recipes = []; recipesRefreshing = false; recipesError = nil; recipesReceivedAt = nil
        }
        config = proposed
        samplingSchedule = updatedSchedule
        readings = readings.filter { id, _ in unchanged.contains(id) }
        updateMenuBarSummary()
        publishSamplingState()
        message = nil
    }

    func management() throws -> ManagementClient {
        guard let node = config.nodes.first(where: { $0.id == config.controllerNodeId }) else {
            throw ValidationError("请先登记并选择管理协调节点")
        }
        return ManagementClient(node: node)
    }

    func searchDocuments() -> [SearchDocument] {
        let pages = AppPage.allCases.map { item in
            SearchDocument(kind: .page, objectId: item.rawValue, title: item.rawValue, subtitle: "打开页面" + (item.shortcut.map { " · ⌘" + $0 } ?? ""))
        }
        return GlobalSearchCatalog.documents(config: config, catalog: serviceCatalog, inventory: modelInventory, recipes: recipes, modes: modes, tasks: tasks, pages: pages)
    }

    func refreshSearchData() async {
        let generation = controlGeneration
        if controlRefreshing {
            let deadline = ProcessInfo.processInfo.systemUptime+30
            while controlRefreshing, ProcessInfo.processInfo.systemUptime < deadline, !Task.isCancelled {
                do { try await Task.sleep(nanoseconds: 100_000_000) } catch { return }
            }
        } else { await refreshControl() }
        guard !Task.isCancelled, generation == controlGeneration else { return }
        await refreshInventory()
        guard !Task.isCancelled, generation == controlGeneration else { return }
        await refreshRecipes()
    }

    func chooseSearchResult(_ document: SearchDocument, generation: UUID) -> Bool {
        guard generation == controlGeneration, let current = searchDocuments().first(where: { $0.id == document.id }), let destination = current.destination else {
            message = "搜索对象或连接已变化，请重新读取后再选择"; return false
        }
        page = destination.rawValue
        searchSelection = current.kind == .page ? nil : current
        searchPresented = false; return true
    }

    func clearSearchSelection() { searchSelection = nil }
    func matchesSearch(_ kind: SearchKind, objectId: String, parentId: String? = nil) -> Bool {
        guard let selection = searchSelection, selection.kind == kind else { return true }
        return selection.objectId == objectId && selection.parentId == parentId
    }

    func refreshControl() async {
        guard !controlRefreshing, !config.nodes.isEmpty else { return }
        reloadPendingSubmission()
        controlRefreshing = true; defer { controlRefreshing = false }
        let generation = controlGeneration
        do {
            let client = try management()
            let caps: ControllerCapabilities = try await client.call("system.capabilities")
            let modeList: [ModeRevision] = try await client.call("modes.list")
            let taskList: [ManagedTask] = try await client.call("tasks.list")
            let catalog: ServiceCatalog = try await client.call("catalog.get")
            guard generation == controlGeneration else { return }
            capabilities = caps; modes = modeList; tasks = taskList; serviceCatalog = catalog; controlError = nil
        } catch {
            guard generation == controlGeneration else { return }
            capabilities = nil; serviceCatalog = nil; controlError = error.localizedDescription
        }
    }

    func refreshInventory() async {
        guard !inventoryRefreshing, capabilities?.modelInventory == true else { return }
        let generation = controlGeneration
        inventoryRefreshing = true
        defer { if generation == controlGeneration { inventoryRefreshing = false } }
        do {
            let client = try management()
            let inventory: ModelInventorySnapshot = try await client.call("inventory.get")
            guard generation == controlGeneration else { return }
            modelInventory = inventory; inventoryError = nil
        } catch {
            guard generation == controlGeneration else { return }
            inventoryError = error.localizedDescription
        }
    }

    func refreshRecipes() async {
        guard !recipesRefreshing, capabilities?.modelRecipes == true else { return }
        let generation = controlGeneration
        recipesRefreshing = true
        defer { if generation == controlGeneration { recipesRefreshing = false } }
        do {
            let values: [ModelRecipe] = try await management().call("recipes.list")
            guard generation == controlGeneration else { return }
            recipes = values; recipesError = nil; recipesReceivedAt = Date()
        } catch {
            guard generation == controlGeneration else { return }
            recipesError = error.localizedDescription
        }
    }

    func saveMode(_ draft: ModeDraft, editing: ModeRevision?, catalog: ServiceCatalog?) async throws {
        let params = try draft.parameters(editing: editing, catalog: catalog)
        guard await submitModeConfiguration(.modeSave, payload: params, generation: controlGeneration) else { throw ValidationError(submissionNotice ?? "模式配置仍待确认，请查询原任务") }
    }

    func cloneMode(_ mode: ModeRevision, generation: UUID) async {
        _ = await submitModeConfiguration(.modeClone, payload: ["mode_id": .string(mode.id), "revision": .int(mode.revision), "name": .string(String(mode.name.prefix(72)) + " 副本")], generation: generation)
    }

    func archiveMode(_ mode: ModeRevision, generation: UUID) async {
        _ = await submitModeConfiguration(.modeArchive, payload: ["mode_id": .string(mode.id), "expected_revision": .int(mode.revision)], generation: generation)
    }

    private func submitModeConfiguration(_ action: ManagedOperation, payload: [String: RPCValue], generation: UUID) async -> Bool {
        guard !submissionInFlight else { return false }
        reloadPendingSubmission()
        do {
            guard generation == controlGeneration, pendingSubmission == nil, submissionStorageError == nil,
                  let capabilities, capabilities.allowsModeConfiguration(action) else { throw ValidationError("请先处理原提交，并确认当前服务支持持久模式配置任务") }
            if case let .string(id)? = payload["mode_id"] {
                let revision = payload["expected_revision"] ?? payload["revision"]
                guard let current = modes.first(where: { $0.id == id }), revision == .int(current.revision) else { throw ValidationError("模式已更新或归档，请重新读取") }
            }
            let operation = try OperationSubmission(action: action, payload: payload, identity: capabilities.identity, controller: management().node)
            try operation.validateCatalogRevision(serviceCatalog?.registryRevision)
            try submissionJournal.saveOperation(operation); pendingSubmission = .operation(operation)
        } catch {
            reloadPendingSubmission(); submissionNotice = "尚未发送模式配置：" + error.localizedDescription; return false
        }
        return await resolvePendingSubmission(allowSubmit: true, expected: pendingSubmission)
    }

    func saveRegistry(_ draft: RegistryDraft, controller: NodeConnection, generation: UUID) async -> (accepted: Bool, notice: String?) {
        guard !submissionInFlight else { return (false, "另一请求正在处理，本次目录配置尚未发送。") }; reloadPendingSubmission()
        do {
            guard generation == controlGeneration, pendingSubmission == nil, submissionStorageError == nil,
                  let capabilities, capabilities.allowsConfiguration(.registrySave), try management().node == controller else { throw ValidationError("原连接、编辑能力或待确认状态已变化") }
            let snapshot: RegistrySnapshot = try await ManagementClient(node: controller).call("registry.get")
            let current = try RegistryDraft(snapshot: snapshot)
            guard !submissionInFlight, generation == controlGeneration, current.revision == draft.revision else { throw ValidationError("登记目录或提交状态已变化，请重新核对后保存") }
            let operation = try OperationSubmission(action: .registrySave, payload: draft.parameters(), identity: capabilities.identity, controller: controller)
            try operation.validateCatalogRevision(current.revision == 0 ? nil : current.revision)
            try submissionJournal.saveOperation(operation); pendingSubmission = .operation(operation)
        } catch {
            reloadPendingSubmission(); let message = "尚未发送本次目录配置：" + error.localizedDescription
            submissionNotice = message; return (false, message)
        }
        let accepted = await resolvePendingSubmission(allowSubmit: true, expected: pendingSubmission)
        return (accepted, accepted ? nil : "本次目录配置结果尚未确认，请在主窗口核对原待确认请求。")
    }

    @discardableResult
    func inspectController() async -> InspectionReference? {
        guard !submissionInFlight else { return nil }
        reloadPendingSubmission()
        let generation = controlGeneration
        do {
            guard pendingSubmission == nil, submissionStorageError == nil, let capabilities else { throw ValidationError("请先处理原待确认操作并连接管理节点") }
            let operation = try OperationSubmission(action: .inspect, payload: [:], identity: capabilities.identity, controller: management().node)
            guard operation.permitsSubmit(capabilities) else { throw ValidationError("当前身份或组件不支持只读诊断采集") }
            try submissionJournal.saveOperation(operation); pendingSubmission = .operation(operation)
        } catch { submissionNotice = "尚未发送诊断请求：" + error.localizedDescription; return nil }
        guard await resolvePendingSubmission(allowSubmit: true, expected: pendingSubmission), generation == controlGeneration else { return nil }
        return lastInspection
    }

    func submitBackup(_ action: ManagedOperation, artifact: BackupArtifact?, controller: NodeConnection, identity: String, generation: UUID) async -> Bool {
        guard !submissionInFlight else { return false }; reloadPendingSubmission()
        do {
            guard action.isBackupOperation, generation == controlGeneration, pendingSubmission == nil, submissionStorageError == nil,
                  let capabilities, capabilities.identity == identity, try management().node == controller,
                  action == .createBackup ? artifact == nil : artifact != nil else { throw ValidationError("原备份连接、身份或选择已变化") }
            let operation = try OperationSubmission(action: action, payload: artifact?.verificationPayload ?? [:], identity: identity, controller: controller)
            guard operation.permitsSubmit(capabilities) else { throw ValidationError("当前管理员备份能力尚未开放") }
            if let artifact {
                let current: BackupArtifact = try await ManagementClient(node: controller).call("backups.get", ["backup_id": .string(artifact.id)])
                try operation.validateCurrentBackup(current)
            }
            guard !submissionInFlight, generation == controlGeneration else { throw ValidationError("备份检查期间连接已变化") }
            try submissionJournal.saveOperation(operation); pendingSubmission = .operation(operation)
        } catch { reloadPendingSubmission(); submissionNotice = "尚未发送备份请求：" + error.localizedDescription; return false }
        return await resolvePendingSubmission(allowSubmit: true, expected: pendingSubmission)
    }

    func submitStorageCleanup(_ plan: StorageCleanupPlan, artifact: StorageArtifact, controller: NodeConnection, identity: String, generation: UUID, receivedAt: Date) async -> (accepted: Bool, notice: String?) {
        guard !submissionInFlight else { return (false, "另一请求正在处理，本次清理尚未发送。") }; reloadPendingSubmission()
        do {
            guard generation == controlGeneration, pendingSubmission == nil, submissionStorageError == nil, capabilities?.identity == identity, capabilities?.allowsStorageCleanup == true, try management().node == controller else { throw ValidationError("原存储连接、权限或待确认状态已变化") }
            let operation = try OperationSubmission(cleanup: plan, artifact: artifact, identity: identity, controller: controller, receivedAt: receivedAt)
            try submissionJournal.saveOperation(operation); pendingSubmission = .operation(operation)
        } catch {
            reloadPendingSubmission(); let message = "尚未发送本次清理请求：" + error.localizedDescription
            submissionNotice = message; return (false, message)
        }
        let accepted = await resolvePendingSubmission(allowSubmit: true, expected: pendingSubmission)
        return (accepted, accepted ? nil : "本次清理结果尚未确认，请在主窗口核对原待确认请求。")
    }

    func submitDownload(_ operation: OperationSubmission, generation: UUID) async -> (accepted: Bool, notice: String?) {
        guard !submissionInFlight else { return (false, "另一请求正在处理，本次下载操作尚未发送。") }; reloadPendingSubmission()
        do {
            guard operation.action.isDownloadOperation, generation == controlGeneration, pendingSubmission == nil, submissionStorageError == nil,
                  let current = capabilities, operation.permitsSubmit(current), operation.matchesController(try management().node) else { throw ValidationError("原下载连接、身份、能力或待确认状态已变化") }
            try operation.validateForRetry(identity: current.identity)
            try submissionJournal.saveOperation(operation); pendingSubmission = .operation(operation)
        } catch {
            reloadPendingSubmission(); let message = "尚未发送本次下载请求：" + error.localizedDescription
            submissionNotice = message; return (false, message)
        }
        let accepted = await resolvePendingSubmission(allowSubmit: true, expected: pendingSubmission)
        return (accepted, accepted ? nil : "本次下载操作结果尚未确认，请在主窗口核对原待确认请求。")
    }

    func cancelDownload(_ task: ManagedTask, controller: NodeConnection, identity: String, generation: UUID) async -> Bool {
        do {
            guard generation == controlGeneration, try management().node == controller, capabilities?.identity == identity, task.action == "download_model" else { throw ValidationError("原下载连接或身份已变化") }
            let client = ManagementClient(node: controller), current: ControllerCapabilities = try await client.call("system.capabilities")
            guard generation == controlGeneration, current.identity == identity, current.allowsDownload(.pauseDownload) else { throw ValidationError("当前身份或组件不允许取消原下载") }
            let original: ManagedTask = try await client.call("tasks.get", ["task_id": .string(task.id)])
            guard generation == controlGeneration, original.id == task.id, original.actor == task.actor, original.action == task.action, original.idemKey == task.idemKey, original.payload == task.payload, original.canRequestCancel else { throw ValidationError("原下载状态或身份已变化，请重新读取") }
            let response: ManagedTask = try await client.call("tasks.cancel", ["task_id": .string(task.id)])
            guard response.id == task.id, response.actor == task.actor, response.action == task.action, response.idemKey == task.idemKey, response.payload == task.payload else { throw ValidationError("原取消结果尚未确认，请查询同一任务") }
            if generation == controlGeneration { submissionNotice = "原下载取消申请已提交；是否已经关闭请查询原任务。"; await refreshControl() }
            return true
        } catch { if generation == controlGeneration { submissionNotice = "下载取消尚未确认：" + error.localizedDescription }; return false }
    }

    func downloadBackup(_ artifact: BackupArtifact, to destination: URL, controller: NodeConnection, identity: String, generation: UUID) async {
        guard !backupDownloading else { return }
        let scope = BackupTransferScope(controller: controller, identity: identity, generation: generation)
        backupScope = scope
        backupDownloading = true; backupProgress = 0; backupNotice = nil; backupSavedURL = nil
        defer { backupDownloading = false }
        let started = await backupWork.perform {
            do {
                let client = ManagementClient(node: controller)
                let caps: ControllerCapabilities = try await client.call("system.capabilities")
                guard caps.identity == identity, caps.allowsBackupDownload else { throw ValidationError("原身份或下载能力已变化") }
                let current: BackupArtifact = try await client.call("backups.get", ["backup_id": .string(artifact.id)])
                guard current.raw == artifact.raw else { throw ValidationError("原备份元数据已变化，请重新读取") }
                try await BackupDownload.download(artifact: artifact, to: destination, fetch: { offset, length in
                    try await client.call("backups.chunk", artifact.verificationPayload.merging(["offset": .int(offset), "length": .int(length)]) { _, new in new })
                }, check: {
                    try await MainActor.run {
                        try Task.checkCancellation()
                        guard self.monitoringStarted, generation == self.controlGeneration, try self.management().node == controller,
                              self.capabilities?.identity == identity, self.capabilities?.allowsBackupDownload == true else { throw ValidationError("原下载连接或身份已变化") }
                    }
                }, progress: { done, total in await MainActor.run { if self.backupTransferIsCurrent { self.backupProgress = Double(done)/Double(total) } } })
                guard self.backupScope == scope, self.backupTransferIsCurrent else {
                    self.message = "原协调节点“" + controller.label + "”的完整备份已写入所选位置；当前连接已变化。"
                    return
                }
                self.backupSavedURL = destination; self.backupNotice = "完整备份已保存，分片和整包摘要已核对。"
            } catch is CancellationError { if self.backupScope == scope, self.backupTransferIsCurrent { self.backupNotice = "下载已取消；未发布未完成文件。" } }
            catch { if self.backupScope == scope, self.backupTransferIsCurrent { self.backupNotice = "下载未确认：" + error.localizedDescription + "。请检查所选位置；重新下载需使用新的文件名。" } }
        }
        if !started { backupNotice = "下载尚未受理：另一下载正在收尾，或应用正在退出。" }
    }

    func cancelBackupDownload() async {
        let original = backupWork.stop(); await original?.value
        if monitoringStarted { backupWork.start() }
    }

    func submitScheduleConfiguration(_ action: ManagedOperation, payload: [String: RPCValue], controller: NodeConnection, identity: String, generation: UUID) async -> Bool {
        guard !submissionInFlight else { return false }; reloadPendingSubmission()
        do {
            guard generation == controlGeneration, pendingSubmission == nil, submissionStorageError == nil,
                  let capabilities, capabilities.identity == identity, try management().node == controller else { throw ValidationError("原预约连接、身份或待确认状态已变化") }
            let operation = try OperationSubmission(action: action, payload: payload, identity: identity, controller: controller)
            guard operation.permitsSubmit(capabilities) else { throw ValidationError("当前预约动作或权限不可用") }
            try await validateCurrentSchedule(operation, client: ManagementClient(node: controller), generation: generation)
            guard !submissionInFlight, generation == controlGeneration else { throw ValidationError("预约检查期间连接已变化") }
            try submissionJournal.saveOperation(operation); pendingSubmission = .operation(operation)
        } catch { reloadPendingSubmission(); submissionNotice = "尚未发送预约配置：" + error.localizedDescription; return false }
        return await resolvePendingSubmission(allowSubmit: true, expected: pendingSubmission)
    }

    private func validateCurrentSchedule(_ operation: OperationSubmission, client: ManagementClient, generation: UUID) async throws {
        guard operation.action.isScheduleConfiguration else { throw ValidationError("预约配置动作无效") }
        if case let .string(id)? = operation.payload["schedule_id"] {
            let page: ScheduledPage = try await client.call("schedules.list", ["limit": .int(200)])
            try page.validate(limit: 200, before: nil, includeArchived: false)
            guard page.nextBefore == nil else { throw ValidationError("预约清单不完整，请重新读取") }
            try operation.validateCurrentSchedule(page.items.first(where: { $0.id == id })?.definition)
        }
        guard generation == controlGeneration else { throw ValidationError("预约复核期间连接已变化") }
    }

    func submitAlertOperation(_ action: ManagedOperation, payload: [String: RPCValue], controller: NodeConnection, identity: String, generation: UUID, reviewedAt: Date) async -> Bool {
        guard !submissionInFlight else { return false }; reloadPendingSubmission()
        do {
            guard action.isAlertOperation, generation == controlGeneration, pendingSubmission == nil, submissionStorageError == nil,
                  let capabilities, capabilities.identity == identity, capabilities.allowsAlertOperation(action),
                  try management().node == controller, (0...120).contains(Date().timeIntervalSince(reviewedAt)) else { throw ValidationError("告警确认、原连接、身份或能力已变化，请重新检查") }
            let operation = try OperationSubmission(action: action, payload: payload, identity: identity, controller: controller)
            try await validateCurrentAlert(operation, client: ManagementClient(node: controller), generation: generation)
            guard !submissionInFlight, generation == controlGeneration, (0...120).contains(Date().timeIntervalSince(reviewedAt)) else { throw ValidationError("告警检查期间连接或确认已过期") }
            try submissionJournal.saveOperation(operation); pendingSubmission = .operation(operation)
        } catch { reloadPendingSubmission(); submissionNotice = "尚未发送告警管理请求：" + error.localizedDescription; return false }
        return await resolvePendingSubmission(allowSubmit: true, expected: pendingSubmission)
    }

    private func validateCurrentAlert(_ operation: OperationSubmission, client: ManagementClient, generation: UUID) async throws {
        if operation.action == .alertRuleSave {
            let snapshot: RegistrySnapshot = try await client.call("registry.get")
            let registry = try RegistryDraft(snapshot: snapshot)
            let rules: [AlertRule] = try await client.call("alerts.rules")
            try operation.validateAlertRules(rules, catalogRevision: registry.revision == 0 ? nil : registry.revision)
        } else {
            let incident: AlertIncident = try await client.call("alerts.get", operation.payload.filter { $0.key == "incident_id" })
            try operation.validateAlertIncident(incident)
        }
        guard generation == controlGeneration else { throw ValidationError("告警复核期间原连接已变化") }
    }

    func submitMaintenance(_ plan: MaintenancePlan, selection: MaintenanceSelection, controller: NodeConnection, identity: String, generation: UUID, receivedAt: Date) async -> Bool {
        guard !submissionInFlight else { return false }; reloadPendingSubmission()
        do {
            guard generation == controlGeneration, try management().node == controller, pendingSubmission == nil, submissionStorageError == nil,
                  let capabilities, capabilities.identity == identity, capabilities.allowsMaintenanceSubmit else { throw ValidationError("维护确认的连接、身份或能力已变化") }
            let operation = try OperationSubmission(maintenance: plan, selection: selection, identity: identity, controller: controller, receivedAt: receivedAt)
            try operation.validateCatalogRevision(serviceCatalog?.registryRevision)
            try submissionJournal.saveOperation(operation); pendingSubmission = .operation(operation)
        } catch { reloadPendingSubmission(); submissionNotice = "尚未发送维护请求：" + error.localizedDescription; return false }
        return await resolvePendingSubmission(allowSubmit: true, expected: pendingSubmission)
    }

    func submitIngress(_ plan: IngressMigrationPlan, direction: String, controller: NodeConnection, identity: String, generation: UUID, receivedAt: Date) async -> Bool {
        do { return await persistIngress(try OperationSubmission(migration: plan, direction: direction, identity: identity, controller: controller, receivedAt: receivedAt), generation: generation) }
        catch { submissionNotice = "尚未发送迁移请求：" + error.localizedDescription; return false }
    }

    func submitIngressRecovery(_ plan: IngressRecoveryPlan, direction: String, taskID: String, controller: NodeConnection, identity: String, generation: UUID, receivedAt: Date) async -> Bool {
        do {
            guard let capabilities, capabilities.allowsIngressRecovery(plan) else { throw ValidationError("当前组件未声明支持本次恢复确认版本") }
            return await persistIngress(try OperationSubmission(ingressRecovery: plan, direction: direction, identity: identity, taskID: taskID, controller: controller, receivedAt: receivedAt), generation: generation)
        }
        catch { submissionNotice = "尚未发送恢复申请：" + error.localizedDescription; return false }
    }

    private func persistIngress(_ operation: OperationSubmission, generation: UUID) async -> Bool {
        guard !submissionInFlight else { return false }; reloadPendingSubmission()
        do {
            guard generation == controlGeneration, try management().node == operation.controller, pendingSubmission == nil, submissionStorageError == nil,
                  let capabilities, operation.action.isIngressOperation, operation.permitsSubmit(capabilities) else { throw ValidationError("入口迁移的连接、身份、能力或本机待确认记录已变化") }
            try submissionJournal.saveOperation(operation); pendingSubmission = .operation(operation)
        } catch { reloadPendingSubmission(); submissionNotice = "尚未发送入口操作：" + error.localizedDescription; return false }
        return await resolvePendingSubmission(allowSubmit: true, expected: pendingSubmission)
    }

    private func validateCurrentIngress(_ operation: OperationSubmission, client: ManagementClient, generation: UUID) async throws {
        let parameters = operation.payload.filter { $0.key == "preview_id" }
        var migration: IngressPreviewStatus?, recovery: IngressRecoveryPreviewStatus?
        if operation.action == .migrateIngress || operation.action == .migrateIngressSuccessor {
            let status: IngressPreviewStatus = try await client.call("ingress.preview.get", parameters); try operation.validateIngressPreview(status); migration = status
        } else {
            let response: [String: RPCValue] = try await client.call("ingress.recovery.preview.get", parameters)
            guard case let .object(raw)? = response["plan"], case let .string(taskID)? = raw["parent_task_id"], taskID.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil else { throw ValidationError("原恢复确认缺少父任务") }
            let parent: ManagedTask = try await client.call("tasks.get", ["task_id": .string(taskID)])
            let records: [String: RPCValue] = try await client.call("tasks.result", ["task_id": .string(taskID)])
            guard parent.id == taskID, case let .object(rawPlan)? = records["ingress-plan"] else { throw ValidationError("原迁移计划缺失") }
            let original = try IngressMigrationPlan(raw: rawPlan); try original.validateTask(parent)
            let status = try IngressRecoveryPreviewStatus(raw: response, original: original, taskID: taskID); try operation.validateIngressRecoveryPreview(status); recovery = status
        }
        let current: ControllerCapabilities = try await client.call("system.capabilities")
        try Task.checkCancellation()
        guard generation == controlGeneration, client.node == (try? management().node), operation.permitsSubmit(current) else { throw ValidationError("入口复核期间连接、身份或授权已变化") }
        if let recovery { guard current.allowsIngressRecovery(recovery.plan) else { throw ValidationError("恢复确认版本能力已变化，尚未发送") } }
        if let migration { try operation.validateIngressPreview(migration) }; if let recovery { try operation.validateIngressRecoveryPreview(recovery) }
        try operation.validateForRetry(identity: current.identity); _ = try submissionJournal.loadPending(expected: .operation(operation))
    }

    private func validateCurrentMaintenance(_ operation: OperationSubmission, client: ManagementClient, generation: UUID) async throws {
        let preview: MaintenancePreviewStatus = try await client.call("maintenance.preview.get", operation.payload.filter { $0.key == "preview_id" })
        try operation.validateMaintenancePreview(preview)
        let catalog: ServiceCatalog = try await client.call("catalog.get")
        try operation.validateCatalogRevision(catalog.registryRevision)
        let current: ControllerCapabilities = try await client.call("system.capabilities")
        guard generation == controlGeneration, client.node == (try? management().node), operation.permitsSubmit(current) else { throw ValidationError("维护复核期间连接、身份或当前授权已变化") }
        try operation.validateMaintenancePreview(preview); try operation.validateForRetry(identity: current.identity)
    }

    func cancelTask(_ task: ManagedTask) async {
        let generation = controlGeneration
        do {
            let _: ManagedTask = try await management().call("tasks.cancel", ["task_id": .string(task.id)])
            guard generation == controlGeneration else { return }
            await refreshControl()
        } catch { if generation == controlGeneration { controlError = error.localizedDescription } }
    }

    func reloadPendingSubmission() {
        do { pendingSubmission = try submissionJournal.loadPending(); submissionStorageError = nil }
        catch { submissionStorageError = "待确认提交记录无法读取，已阻止新提交：" + error.localizedDescription }
    }

    func reloadRecoveryDraft() {
        do { pendingRecoveryDraft = try submissionJournal.loadRecoveryDraft(); recoveryDraftStorageError = nil }
        catch { recoveryDraftStorageError = "恢复草案原请求无法读取：" + error.localizedDescription }
    }

    func reloadCompletion() {
        do {
            let saved = try submissionJournal.loadCompletion()
            if pendingCompletion != saved { completionReceipt = nil; completionNotice = nil }
            pendingCompletion = saved; completionStorageError = nil
        }
        catch { completionStorageError = "原收尾记录无法读取，已阻止新确认：" + error.localizedDescription }
    }

    private func completionScopeMatches(_ request: MaintenanceCompletionRequest, generation: UUID) -> Bool {
        guard generation == controlGeneration, let current = try? management().node, request.matchesController(current),
              let identity = capabilities?.identity, identity.utf8.elementsEqual(request.identity.utf8), capabilities?.role == "admin" else { return false }
        return true
    }

    func prepareCompletion(_ preview: MaintenanceCompletionPreview, controller: NodeConnection, identity: String, generation: UUID, receivedUptime: Double, replacing: MaintenanceCompletionRequest? = nil) async {
        guard !completionInFlight else { return }; completionInFlight = true; defer { completionInFlight = false }; completionNotice = nil
        completionNoticeTask = preview.taskID; completionNoticeNode = preview.nodeID; completionNoticeIdentity = identity; completionNoticeController = controller
        do {
            reloadCompletion()
            guard completionStorageError == nil, generation == controlGeneration, controller == (try management().node),
                  capabilities?.role == "admin", let currentIdentity = capabilities?.identity, currentIdentity.utf8.elementsEqual(identity.utf8),
                  (0...30).contains(ProcessInfo.processInfo.systemUptime - receivedUptime), preview.isFresh(at: Date()) else { throw ValidationError("连接、管理员身份或收尾候选已变化") }
            let request: MaintenanceCompletionRequest
            if let old = replacing {
                guard pendingCompletion == old, let receipt = completionReceipt, receipt.matches(old), receipt.state == "accepted", let oldID = receipt.requestID, capabilities?.maintenanceCompletionReplace == true else { throw ValidationError("原请求尚未查询为可替换的未领取状态") }
                request = try MaintenanceCompletionRequest(preview: preview, identity: identity, controller: controller, replaceRequestID: oldID, replacing: old)
                try submissionJournal.replaceCompletion(request, replacing: old, receipt: receipt)
            } else {
                guard pendingCompletion == nil, capabilities?.maintenanceCompletionAccept == true else { throw ValidationError("存在原收尾待确认或收尾能力未启用") }
                request = try MaintenanceCompletionRequest(preview: preview, identity: identity, controller: controller)
                try submissionJournal.saveCompletion(request)
            }
            pendingCompletion = request; completionReceipt = nil
            try submissionJournal.confirmCompletionDurable(request)
            completionInFlight = false
            await resolveCompletion(request, allowSubmit: true)
        } catch {
            reloadCompletion(); completionNotice = "原收尾未确认，请查询持久记录：" + error.localizedDescription
        }
    }

    func resolveCompletion(_ request: MaintenanceCompletionRequest, allowSubmit: Bool = false, reconcile: Bool = false) async {
        guard !completionInFlight else { return }; completionInFlight = true; defer { completionInFlight = false }
        completionNotice = nil; let generation = controlGeneration
        completionNoticeTask = request.taskID; completionNoticeNode = request.nodeID; completionNoticeIdentity = request.identity; completionNoticeController = request.controller
        do {
            guard pendingCompletion == request, completionScopeMatches(request, generation: generation), capabilities?.maintenanceCompletionFind == true else { throw ValidationError("请切回原管理连接和管理员身份，查询原请求") }
            let client = ManagementClient(node: request.controller), fresh: ControllerCapabilities = try await client.call("system.capabilities")
            guard fresh.identity.utf8.elementsEqual(request.identity.utf8), fresh.role == "admin", fresh.maintenanceCompletionFind == true else { throw ValidationError("远端管理员身份或查询能力已变化") }
            var found: [String: RPCValue] = try await client.call("maintenance.completion.find", request.findParameters)
            try Task.checkCancellation()
            guard pendingCompletion == request, completionScopeMatches(request, generation: generation) else { throw ValidationError("原收尾查询期间连接或身份已变化") }
            var receipt = try MaintenanceCompletionReceipt(raw: found, request: request)
            if reconcile && receipt.state == "sending" {
                guard fresh.maintenanceCompletionReconcile == true, capabilities?.maintenanceCompletionReconcile == true, let id = receipt.requestID else { throw ValidationError("原回执查询能力未就绪") }
                let result: [String: RPCValue] = try await client.call("maintenance.completion.reconcile", request.findParameters)
                guard result["parent_task_id"] == .string(request.taskID), result["node_id"] == .string(request.nodeID), result["recovery_id"] == .string(id), result["services_restored"] == .bool(false), result["business_verified"] == .bool(false), [RPCValue.string("pending"), .string("confirmed")].contains(result["state"] ?? .null) else { throw ValidationError("原收尾对账回执不一致") }
                found = try await client.call("maintenance.completion.find", request.findParameters)
                try Task.checkCancellation()
                guard pendingCompletion == request, completionScopeMatches(request, generation: generation) else { throw ValidationError("原回执核对期间连接或身份已变化") }
                receipt = try MaintenanceCompletionReceipt(raw: found, request: request)
            }
            var previous: [String: RPCValue]?
            if receipt.state == nil, allowSubmit, let parameters = request.previousFindParameters {
                previous = try await client.call("maintenance.completion.find", parameters)
                try Task.checkCancellation()
                guard pendingCompletion == request, completionScopeMatches(request, generation: generation) else { throw ValidationError("旧请求查询期间连接或身份已变化") }
            }
            let canWrite = request.replaceRequestID == nil ? fresh.maintenanceCompletionAccept == true && capabilities?.maintenanceCompletionAccept == true : fresh.maintenanceCompletionReplace == true && capabilities?.maintenanceCompletionReplace == true
            var decision = try MaintenanceCompletionResolution.decide(request: request, result: found, previous: previous, allowSubmit: allowSubmit, writeAvailable: canWrite)
            if decision == .submit {
                try submissionJournal.confirmCompletionDurable(request)
                guard pendingCompletion == request, completionScopeMatches(request, generation: generation) else { throw ValidationError("发送前原连接或身份已变化") }
                found = try await client.call(request.method, request.parameters)
                try Task.checkCancellation()
                guard pendingCompletion == request, completionScopeMatches(request, generation: generation) else { throw ValidationError("原收尾受理回执到达时连接或身份已变化") }
                receipt = try MaintenanceCompletionReceipt(raw: found, request: request)
                decision = try MaintenanceCompletionResolution.decide(request: request, result: found, previous: nil, allowSubmit: false, writeAvailable: false)
            }
            try submissionJournal.confirmCompletionDurable(request)
            completionReceipt = receipt
            switch decision {
            case .notFound: completionNotice = "尚未找到原请求；记录保留，可按原编号重试。"
            case .accepted: completionNotice = "原请求已受理，尚未确认节点收尾；原任务锁继续保留。"
            case .sending: completionNotice = "原请求已领取，结果尚未确认；只能查询原回执，不能重发。"
            case .confirmed:
                try submissionJournal.clearCompletion(request, receipt: receipt); pendingCompletion = nil; completionReceipt = nil
                completionNotice = "原电源联锁收尾已核对；服务恢复与业务验证仍需单独处理。"
            case .replaced: completionNotice = "原请求已被替换；请核对替换请求，原记录继续保留。"
            case .submit: throw ValidationError("原收尾结果尚未确认")
            }
        } catch is CancellationError { completionNotice = "查询中断，原收尾请求继续保留。" }
        catch { reloadCompletion(); completionNotice = "原收尾结果未确认，请核对本机记录：" + error.localizedDescription }
    }

    func withdrawCompletion(_ request: MaintenanceCompletionRequest) async {
        guard !completionInFlight else { return }; completionInFlight = true; defer { completionInFlight = false }
        completionNotice = nil; completionNoticeTask = request.taskID; completionNoticeNode = request.nodeID; completionNoticeIdentity = request.identity; completionNoticeController = request.controller
        let generation = controlGeneration
        do {
            guard pendingCompletion == request, completionScopeMatches(request, generation: generation), capabilities?.maintenanceCompletionWithdraw == true else { throw ValidationError("原连接、管理员身份或撤回能力已变化") }
            let client = ManagementClient(node: request.controller), fresh: ControllerCapabilities = try await client.call("system.capabilities")
            guard fresh.identity.utf8.elementsEqual(request.identity.utf8), fresh.role == "admin", fresh.maintenanceCompletionWithdraw == true, pendingCompletion == request, completionScopeMatches(request, generation: generation) else { throw ValidationError("远端管理员身份或撤回能力已变化") }
            try submissionJournal.confirmCompletionDurable(request)
            let raw: [String: RPCValue] = try await client.call("maintenance.completion.withdraw", request.withdrawalParameters)
            try Task.checkCancellation()
            guard pendingCompletion == request, completionScopeMatches(request, generation: generation) else { throw ValidationError("撤回回执到达时原连接或身份已变化") }
            let receipt = try MaintenanceCompletionWithdrawal(raw: raw, request: request)
            if receipt.withdrawn {
                try submissionJournal.finishCompletionWithdrawal(request, receipt: receipt); reloadCompletion()
                completionNotice = pendingCompletion == nil ? "未受理的原请求已封存；迟到确认不会执行。" : "替换请求已封存，已恢复上一条原请求，请继续查询。"
            } else {
                completionReceipt = receipt.intent
                completionNotice = "原请求已受理，不能撤回；请查询原状态或原回执。"
            }
        } catch is CancellationError { completionNotice = "撤回中断，原收尾请求继续保留。" }
        catch { reloadCompletion(); completionNotice = "撤回未确认，请核对本机记录：" + error.localizedDescription }
    }

    func prepareRecoveryDraft(plan: MaintenancePlan, taskID: String, choice: [String: RPCValue], controller: NodeConnection, identity: String, generation: UUID) async {
        guard !recoveryDraftInFlight else { return }
        recoveryDraftNotice = nil
        recoveryDraftNoticeTask = taskID; recoveryDraftNoticeController = controller; recoveryDraftNoticeIdentity = identity
        guard pendingRecoveryDraft == nil, recoveryDraftStorageError == nil else { recoveryDraftNotice = "请先处理原待确认草案。"; return }
        reloadRecoveryDraft()
        do {
            guard pendingRecoveryDraft == nil, recoveryDraftStorageError == nil, generation == controlGeneration,
                  try management().node == controller, capabilities?.identity == identity, capabilities?.role == "admin",
                  capabilities?.maintenanceRecoveryDrafts == true, capabilities?.maintenanceRecoveryDraftProtocol == 3 else { throw ValidationError("连接、管理员身份、草案能力或待确认状态已变化") }
            let request = try RecoveryDraftRequest(taskID: taskID, originalPlanSHA: plan.sha256, identity: identity, controller: controller, choice: choice)
            try submissionJournal.saveRecoveryDraft(request); pendingRecoveryDraft = request
            try submissionJournal.confirmRecoveryDraftDurable(request)
            await resolveRecoveryDraft(plan: plan, request: request, allowSubmit: true)
        } catch { if pendingRecoveryDraft == nil { reloadRecoveryDraft() }; recoveryDraftNotice = "草案未确认：" + error.localizedDescription }
    }

    func resolveRecoveryDraft(plan: MaintenancePlan, request: RecoveryDraftRequest, allowSubmit: Bool) async {
        guard !recoveryDraftInFlight else { return }
        recoveryDraftNotice = nil
        recoveryDraftNoticeTask = request.taskID; recoveryDraftNoticeController = request.controller; recoveryDraftNoticeIdentity = request.identity
        recoveryDraftInFlight = true; defer { recoveryDraftInFlight = false }
        let generation = controlGeneration
        do {
            guard pendingRecoveryDraft == request, plan.sha256 == request.originalPlanSHA,
                  request.matchesController(try management().node), capabilities?.identity == request.identity,
                  capabilities?.role == "admin", capabilities?.maintenanceRecoveryDraftProtocol == 3 else { throw ValidationError("请切回原管理连接和管理员身份，再读取原维护任务") }
            let client = ManagementClient(node: request.controller)
            let fresh: ControllerCapabilities = try await client.call("system.capabilities")
            guard fresh.identity == request.identity, fresh.role == "admin", fresh.maintenanceRecoveryDraftProtocol == 3 else { throw ValidationError("远端管理员身份或草案协议已变化") }
            let found: [String: RPCValue] = try await client.call("maintenance.recovery.draft.find", request.findParameters)
            try Task.checkCancellation()
            guard generation == controlGeneration, request.matchesController(try management().node), capabilities?.identity == request.identity, capabilities?.role == "admin", pendingRecoveryDraft == request else { throw ValidationError("查询期间原连接或身份已变化") }
            let raw: [String: RPCValue]
            if case let .object(value)? = found["draft"], Set(found.keys) == ["draft"] { raw = value }
            else if found == ["draft": .null] {
                guard allowSubmit else { recoveryDraftNotice = "尚未找到原草案；原请求仍保留，可用相同编号重试。"; return }
                guard fresh.maintenanceRecoveryDrafts == true, capabilities?.maintenanceRecoveryDrafts == true else { throw ValidationError("当前草案写入能力未启用，原请求保留") }
                try submissionJournal.confirmRecoveryDraftDurable(request)
                raw = try await client.call("maintenance.recovery.draft", request.parameters)
            } else { throw ValidationError("原草案查询回执格式无效") }
            try Task.checkCancellation()
            guard generation == controlGeneration, request.matchesController(try management().node), capabilities?.identity == request.identity, capabilities?.role == "admin", pendingRecoveryDraft == request else { throw ValidationError("回执到达时原连接或身份已变化") }
            let receipt = try MaintenanceRecoveryDraftReceipt(raw: raw, original: plan, request: request)
            try submissionJournal.clearRecoveryDraft(request); pendingRecoveryDraft = nil; recoveryDraftStorageError = nil
            recoveryDraftNotice = "原草案已保存：" + receipt.draftID + "。尚未执行服务恢复或完成业务验证。"
        } catch is CancellationError { recoveryDraftNotice = "查询中断，原草案请求仍保留。" }
        catch { recoveryDraftNotice = "草案结果尚未确认，原请求保留：" + error.localizedDescription }
    }

    func withdrawRecoveryDraft(plan: MaintenancePlan, request: RecoveryDraftRequest) async {
        guard !recoveryDraftInFlight else { return }
        recoveryDraftNotice = nil; recoveryDraftNoticeTask = request.taskID; recoveryDraftNoticeController = request.controller; recoveryDraftNoticeIdentity = request.identity
        recoveryDraftInFlight = true; defer { recoveryDraftInFlight = false }
        let generation = controlGeneration
        do {
            guard pendingRecoveryDraft == request, plan.sha256 == request.originalPlanSHA, request.matchesController(try management().node), capabilities?.identity == request.identity, capabilities?.role == "admin", capabilities?.maintenanceRecoveryDraftWithdraw == true else { throw ValidationError("原连接、管理员身份或封存能力已变化") }
            try submissionJournal.saveRecoveryDraft(request); try submissionJournal.confirmRecoveryDraftDurable(request)
            let client = ManagementClient(node: request.controller)
            let caps: ControllerCapabilities = try await client.call("system.capabilities")
            guard caps.identity == request.identity, caps.role == "admin", caps.maintenanceRecoveryDraftProtocol == 3, caps.maintenanceRecoveryDraftWithdraw == true, generation == controlGeneration, request.matchesController(try management().node), pendingRecoveryDraft == request else { throw ValidationError("远端身份或封存能力已变化") }
            let raw: [String: RPCValue] = try await client.call("maintenance.recovery.draft.withdraw", request.withdrawParameters)
            try Task.checkCancellation()
            guard generation == controlGeneration, request.matchesController(try management().node), capabilities?.identity == request.identity, capabilities?.role == "admin", pendingRecoveryDraft == request else { throw ValidationError("封存回执到达时原连接或身份已变化") }
            let result = try MaintenanceRecoveryDraftWithdrawal(raw: raw, original: plan, request: request)
            try submissionJournal.clearRecoveryDraft(request); pendingRecoveryDraft = nil; recoveryDraftStorageError = nil
            recoveryDraftNotice = result.withdrawn ? "原草案编号已封存，迟到的原请求不能再保存。" : "原草案已保存：" + (result.receipt?.draftID ?? "") + "。尚未执行服务恢复或完成业务验证。"
        } catch is CancellationError { recoveryDraftNotice = "封存结果尚未确认，原请求仍保留。" }
        catch { recoveryDraftNotice = "封存结果尚未确认，原请求仍保留：" + error.localizedDescription }
    }

    func applyMode(_ mode: ModeRevision, plan: ModePlan, controller: NodeConnection, receivedAt: Date, connectionGeneration: UUID) async -> Bool {
        guard !submissionInFlight else { return false }
        reloadPendingSubmission()
        do {
            guard pendingSubmission == nil, submissionStorageError == nil else { throw ValidationError("请先处理已有待确认提交") }
            guard connectionGeneration == controlGeneration, capabilities?.executeModes == true,
                  modes.first(where: { $0.id == mode.id })?.revision == mode.revision,
                  let catalog = serviceCatalog, catalog.registryRevision == mode.catalogRevision else {
                throw ValidationError("连接、模板或控制状态已变化，请重新检查")
            }
            try catalog.validateTargets(scope: mode.scope, desired: mode.desired)
            let submission = try ModeSubmission(mode: mode, plan: plan, controller: controller, receivedAt: receivedAt)
            guard submission.matchesController(try management().node), capabilities?.controlGeneration == submission.controlGeneration else {
                throw ValidationError("预览所用协调节点或控制权版本已变化")
            }
            guard let identity = capabilities?.identity else { throw ValidationError("尚未取得认证身份") }
            let operation = try OperationSubmission(mode: submission, identity: identity)
            try submissionJournal.saveOperation(operation); pendingSubmission = .operation(operation)
        } catch {
            reloadPendingSubmission(); submissionNotice = "尚未发送模式提交：" + error.localizedDescription
            return false
        }
        return await resolvePendingSubmission(allowSubmit: true, expected: pendingSubmission)
    }

    func submitRecipeOperation(_ action: ManagedOperation, payload: [String: RPCValue], controller: NodeConnection, receivedAt: Date, connectionGeneration: UUID) async -> Bool {
        guard !submissionInFlight else { return false }
        reloadPendingSubmission()
        do {
            guard pendingSubmission == nil, submissionStorageError == nil else { throw ValidationError("请先处理已有待确认提交") }
            guard connectionGeneration == controlGeneration, sameRecipeController(controller), capabilities?.authorRecipes == true,
                  (0...120).contains(Date().timeIntervalSince(receivedAt)), let identity = capabilities?.identity else {
                throw ValidationError("连接、权限或配置确认已变化，请重新核对")
            }
            let operation = try OperationSubmission(action: action, payload: payload, identity: identity, controller: controller)
            try operation.validateCatalogRevision(serviceCatalog?.registryRevision)
            try submissionJournal.saveOperation(operation); pendingSubmission = .operation(operation)
        } catch {
            reloadPendingSubmission(); submissionNotice = "尚未发送配方提交：" + error.localizedDescription
            return false
        }
        return await resolvePendingSubmission(allowSubmit: true, expected: pendingSubmission)
    }

    private func sameRecipeController(_ controller: NodeConnection) -> Bool {
        guard let current = try? management().node else { return false }
        return controller == current
    }

    func submitWeightCheck(_ plan: WeightCheckPlan, recipe: ModelRecipe, baselineTaskID: String?, controller: NodeConnection, receivedAt: Date, connectionGeneration: UUID) async -> Bool {
        guard !submissionInFlight else { return false }
        reloadPendingSubmission()
        do {
            guard pendingSubmission == nil, submissionStorageError == nil else { throw ValidationError("请先处理已有待确认提交") }
            guard connectionGeneration == controlGeneration, sameRecipeController(controller), capabilities?.verifyModelFiles == true,
                  capabilities?.role == "admin", let identity = capabilities?.identity else { throw ValidationError("连接或文件校验权限已变化") }
            let operation = try OperationSubmission(weights: plan, recipe: recipe, catalogRevision: serviceCatalog?.registryRevision, baselineTaskID: baselineTaskID, identity: identity, controller: controller, receivedAt: receivedAt)
            try submissionJournal.saveOperation(operation); pendingSubmission = .operation(operation)
        } catch {
            reloadPendingSubmission(); submissionNotice = "尚未发送文件校验：" + error.localizedDescription
            return false
        }
        return await resolvePendingSubmission(allowSubmit: true, expected: pendingSubmission)
    }

    func submitAssessment(_ plan: RecipeAssessmentPlan, recipe: ModelRecipe, baselineTaskID: String, controller: NodeConnection, receivedAt: Date, connectionGeneration: UUID, identity: String) async -> Bool {
        guard !submissionInFlight else { return false }
        reloadPendingSubmission()
        do {
            guard pendingSubmission == nil, submissionStorageError == nil else { throw ValidationError("请先处理已有待确认提交") }
            guard connectionGeneration == controlGeneration, sameRecipeController(controller), capabilities?.modelAssessments == true,
                  capabilities?.assessRecipes == true, capabilities?.role == "admin", capabilities?.identity == identity else { throw ValidationError("连接、认证身份或平台检查权限已变化") }
            let operation = try OperationSubmission(assessment: plan, recipe: recipe, catalogRevision: serviceCatalog?.registryRevision, baselineTaskID: baselineTaskID, identity: identity, controller: controller, receivedAt: receivedAt)
            try submissionJournal.saveOperation(operation); pendingSubmission = .operation(operation)
        } catch {
            reloadPendingSubmission(); submissionNotice = "尚未发送平台检查：" + error.localizedDescription
            return false
        }
        return await resolvePendingSubmission(allowSubmit: true, expected: pendingSubmission)
    }

    private func clearResolvedSubmission(_ submission: PendingSubmission) -> String {
        do { try submissionJournal.clearPending(submission); reloadPendingSubmission(); return "" }
        catch { reloadPendingSubmission(); return "；本地记录清理未确认：" + error.localizedDescription }
    }

    func submitRuntime(_ plan: RecipeRuntimePlan, recipe: ModelRecipe, assessmentTaskID: String, controller: NodeConnection, receivedAt: Date, connectionGeneration: UUID, identity: String) async -> Bool {
        guard !submissionInFlight else { return false }
        reloadPendingSubmission()
        do {
            guard pendingSubmission == nil, submissionStorageError == nil else { throw ValidationError("请先处理已有待确认提交") }
            guard connectionGeneration == controlGeneration, sameRecipeController(controller), let current = capabilities,
                  current.identity == identity else { throw ValidationError("运行时预览的连接或认证身份已变化") }
            let operation = try OperationSubmission(runtime: plan, recipe: recipe, catalogRevision: serviceCatalog?.registryRevision, assessmentTaskID: assessmentTaskID, identity: identity, controller: controller, receivedAt: receivedAt)
            guard operation.permitsSubmit(current) else { throw ValidationError("当前运行时执行能力或计划版本未开放") }
            try submissionJournal.saveOperation(operation); pendingSubmission = .operation(operation)
        } catch {
            reloadPendingSubmission(); submissionNotice = "尚未发送运行时验证：" + error.localizedDescription
            return false
        }
        return await resolvePendingSubmission(allowSubmit: true, expected: pendingSubmission)
    }

    private func acceptedSubmission(_ submission: PendingSubmission, task: ManagedTask, identity: String, session: UUID) async throws {
        try submission.validateAccepted(task, identity: identity)
        var configurationNotice: String?
        if case .operation(let operation) = submission, operation.action.isScheduleConfiguration {
            let values: [String: RPCValue] = try await ManagementClient(node: submission.controller).call("tasks.result", ["task_id": .string(task.id)])
            let outcome = try ScheduleConfigurationOutcome(task: task, checkpoints: values)
            configurationNotice = outcome.archived ? "预约已归档，已受理任务保持原编号" : "预约修订\(outcome.revision)已保存，等待协调节点按计划触发"
        }
        if case .operation(let operation) = submission, operation.action == .inspect {
            let reference = try InspectionReference(submission: operation, task: task)
            if session == controlGeneration { lastInspection = reference }
        }
        if case .operation(let operation) = submission, operation.action.isModeConfiguration {
            let values: [String: RPCValue] = try await ManagementClient(node: submission.controller).call("tasks.result", ["task_id": .string(task.id)])
            let outcome = try ModeConfigurationOutcome(task: task, checkpoints: values)
            configurationNotice = outcome.archived ? "模式配置已归档，运行服务未变" : "模式配置修订\(outcome.revision)已保存，设备运行未变"
        }
        if case .operation(let operation) = submission, operation.action == .registrySave {
            let values: [String: RPCValue] = try await ManagementClient(node: submission.controller).call("tasks.result", ["task_id": .string(task.id)])
            let outcome = try RegistryConfigurationOutcome(task: task, checkpoints: values)
            configurationNotice = "目录修订\(outcome.after.revision)已保存；引用旧目录的模式和配方需重新核对，设备运行未变"
        }
        if case .operation(let operation) = submission, operation.action.isAlertOperation {
            let values: [String: RPCValue] = try await ManagementClient(node: submission.controller).call("tasks.result", ["task_id": .string(task.id)])
            let outcome = try AlertOperationOutcome(task: task, checkpoints: values)
            configurationNotice = outcome.operation.displayName + "已完成；告警记录已更新，未执行设备动作"
        }
        if case .operation(let operation) = submission, [.pauseDownload, .resumeDownload].contains(operation.action) {
            let values: [String: RPCValue] = try await ManagementClient(node: submission.controller).call("tasks.result", ["task_id": .string(task.id)])
            let outcome = try ModelDownloadControlOutcome(task: task, checkpoints: values)
            configurationNotice = outcome.operation == .pauseDownload ? "暂停申请已受理；请在原下载任务确认节点是否已暂停" : "续传申请已受理；原下载已重新排队，结果请查询原任务"
        }
        let cleanup = clearResolvedSubmission(submission)
        submissionNotice = (configurationNotice ?? "协调节点已受理任务，可在任务中心查看进度") + cleanup
        if session == controlGeneration { await refreshControl(); await refreshRecipes() }
        else { submissionNotice = "原协调节点已受理任务，请切回“" + submission.controller.label + "”查看进度" + cleanup }
    }

    func submitRuntimeRecovery(_ review: RuntimeCleanupReview) async -> Bool {
        guard !submissionInFlight else { return false }
        reloadPendingSubmission()
        do {
            guard pendingSubmission == nil, submissionStorageError == nil, review.session == controlGeneration,
                  sameRecipeController(review.controller), capabilities?.identity == review.identity else { throw ValidationError("请先处理原提交，或重新核对原连接与认证身份") }
            let operation = try OperationSubmission(recoveryOf: review.task, plan: review.plan, identity: review.identity, controller: review.controller, receivedAt: review.receivedAt)
            guard let current = capabilities, operation.permitsSubmit(current) else { throw ValidationError("原隔离恢复执行能力尚未开放") }
            try submissionJournal.saveOperation(operation); pendingSubmission = .operation(operation)
        } catch {
            reloadPendingSubmission(); submissionNotice = "尚未发送原隔离清理恢复：" + error.localizedDescription
            return false
        }
        return await resolvePendingSubmission(allowSubmit: true, expected: pendingSubmission)
    }

    func submitModel(_ plan: ModelValidationPlan, context: AssessmentContext, runtimeTaskID: String, receivedAt: Date) async -> Bool {
        guard !submissionInFlight else { return false }; reloadPendingSubmission()
        do {
            guard pendingSubmission == nil, submissionStorageError == nil, context.session == controlGeneration,
                  sameRecipeController(context.controller), capabilities?.identity == context.identity else { throw ValidationError("请先处理原提交，或重新核对GPU预览连接与身份") }
            let operation = try OperationSubmission(model: plan, recipe: context.recipe, catalogRevision: serviceCatalog?.registryRevision, runtimeTaskID: runtimeTaskID, identity: context.identity, controller: context.controller, receivedAt: receivedAt)
            guard let current = capabilities, operation.permitsSubmit(current) else { throw ValidationError("GPU验证能力尚未开放") }
            try submissionJournal.saveOperation(operation); pendingSubmission = .operation(operation)
        } catch { reloadPendingSubmission(); submissionNotice = "尚未发送GPU验证：" + error.localizedDescription; return false }
        return await resolvePendingSubmission(allowSubmit: true, expected: pendingSubmission)
    }

    func submitModelRecovery(_ review: ModelCleanupReview) async -> Bool {
        guard !submissionInFlight else { return false }; reloadPendingSubmission()
        do {
            guard pendingSubmission == nil, submissionStorageError == nil, review.context.session == controlGeneration,
                  sameRecipeController(review.context.controller), capabilities?.identity == review.context.identity else { throw ValidationError("请先处理原提交，或重新核对原GPU任务与身份") }
            let operation = try OperationSubmission(recoveryOfModel: review.history, identity: review.context.identity, controller: review.context.controller, receivedAt: review.receivedAt)
            guard let current = capabilities, operation.permitsSubmit(current) else { throw ValidationError("原GPU恢复能力尚未开放") }
            try submissionJournal.saveOperation(operation); pendingSubmission = .operation(operation)
        } catch { reloadPendingSubmission(); submissionNotice = "尚未发送原GPU恢复：" + error.localizedDescription; return false }
        return await resolvePendingSubmission(allowSubmit: true, expected: pendingSubmission)
    }

    private func acceptedRuntimeRecovery(_ submission: PendingSubmission, receipt: RuntimeRecoveryReceipt, session: UUID) async throws {
        guard case .operation(let operation) = submission else { throw ValidationError("原恢复提交记录格式不符") }
        try operation.validateRecoveryReceipt(receipt)
        let cleanup = clearResolvedSubmission(submission)
        submissionNotice = "原清理恢复请求已受理；容器清理是否完成仍以原任务和节点回执为准" + cleanup
        if session == controlGeneration { await refreshControl() }
        else { submissionNotice = "原协调节点已受理清理恢复请求，请切回原连接核查原任务" + cleanup }
    }

    @discardableResult
    func resolvePendingSubmission(allowSubmit: Bool = false, expected: PendingSubmission? = nil) async -> Bool {
        guard !submissionInFlight else { return false }
        reloadPendingSubmission()
        guard let submission = pendingSubmission, submissionStorageError == nil else { return false }
        guard expected == nil || expected == submission else { submissionNotice = "提交记录已变化，请重新核对待确认操作"; return false }
        submissionInFlight = true; defer { submissionInFlight = false }
        let session = controlGeneration
        do {
            guard submission.matchesController(try management().node) else { throw ValidationError("请切回原协调节点处理这次提交") }
            let client = ManagementClient(node: submission.controller)
            let current: ControllerCapabilities = try await client.call("system.capabilities")
            guard submission.identity == nil || submission.identity == current.identity else { throw ValidationError("认证身份已变化，请切回原身份处理此次提交") }
            if case .operation(let operation) = submission, let namespace = operation.action.recoveryNamespace {
                let lookup: RuntimeRecoveryLookup = try await client.call(namespace + ".recovery.find", operation.parameters)
                try lookup.validate(operation: operation)
                if let receipt = lookup.recovery { try await acceptedRuntimeRecovery(submission, receipt: receipt, session: session); return lookup.isAccepted }
                if lookup.withdrawn { submissionNotice = "原恢复请求已撤销，未取消任何已受理任务" + clearResolvedSubmission(submission); return lookup.isAccepted }
                guard allowSubmit else { submissionNotice = "尚未找到原恢复请求，已保留原编号。可重试原请求或撤销尚未受理的请求。"; return false }
                guard session == controlGeneration, operation.permitsSubmit(current) else { throw ValidationError("当前连接或权限不允许重发原恢复请求") }
                try operation.validateForRetry(identity: current.identity)
                _ = try submissionJournal.loadPending(expected: submission)
                try submissionJournal.confirmPendingDurable(submission)
                let receipt: RuntimeRecoveryReceipt = try await client.call(namespace + ".recover", operation.parameters)
                try await acceptedRuntimeRecovery(submission, receipt: receipt, session: session)
                return true
            }
            let found: TaskLookup = try await client.call("tasks.find", ["key": .string(submission.key)])
            if let task = found.task { try await acceptedSubmission(submission, task: task, identity: current.identity, session: session); return true }
            guard allowSubmit else {
                submissionNotice = submission.action == .inspect
                    ? "尚未找到原诊断任务；可按原编号继续重试只读采集。当前组件不支持撤销诊断请求，原记录保留。"
                    : "尚未找到已受理任务；可重试原请求，或撤销未受理提交。查询结果不代表迟到请求已经停止。"
                return false
            }
            guard session == controlGeneration, submission.permitsSubmit(current) else {
                throw ValidationError("当前身份、能力或连接不允许重试；请先查询原任务")
            }
            try submission.validateForRetry(identity: current.identity)
            guard case .operation(let operation) = submission else { throw ValidationError("旧格式记录仅可查询原任务") }
            if operation.action.isAlertOperation {
                try await validateCurrentAlert(operation, client: client, generation: session)
                try operation.validateForRetry(identity: current.identity)
            }
            if operation.action == .verifyBackup {
                guard case let .string(id)? = operation.payload["backup_id"] else { throw ValidationError("原备份编号缺失") }
                let artifact: BackupArtifact = try await client.call("backups.get", ["backup_id": .string(id)])
                try operation.validateCurrentBackup(artifact)
                guard session == controlGeneration else { throw ValidationError("备份复核期间连接已变化") }
                try operation.validateForRetry(identity: current.identity)
            }
            if operation.action == .cleanupBackup {
                let preview: StorageCleanupPlan = try await client.call("storage.cleanup.preview", operation.payload.filter { ["backup_id", "sha256"].contains($0.key) })
                try operation.validateStoragePreview(preview)
                guard session == controlGeneration else { throw ValidationError("清理复核期间连接已变化") }
                try operation.validateForRetry(identity: current.identity)
            }
            if operation.action.isScheduleConfiguration {
                try await validateCurrentSchedule(operation, client: client, generation: session)
                try operation.validateForRetry(identity: current.identity)
            }
            if operation.action == .maintainPower {
                try await validateCurrentMaintenance(operation, client: client, generation: session)
            }
            if operation.action.isIngressOperation { try await validateCurrentIngress(operation, client: client, generation: session) }
            if operation.action == .registrySave {
                let snapshot: RegistrySnapshot = try await client.call("registry.get")
                let registry = try RegistryDraft(snapshot: snapshot)
                guard session == controlGeneration else { throw ValidationError("目录复核期间连接已变化") }
                try submission.validateCatalogRevision(registry.revision == 0 ? nil : registry.revision)
            } else { try submission.validateCatalogRevision(serviceCatalog?.registryRevision) }
            if operation.action == .verifyRecipeRuntime {
                let preview: RecipeRuntimePlan = try await client.call("recipes.runtime.preview", operation.payload.filter { ["recipe_id", "revision", "assessment_task_id"].contains($0.key) })
                try operation.validateRuntimePreview(preview)
                guard session == controlGeneration else { throw ValidationError("预览复核期间连接已变化") }
                try operation.validateForRetry(identity: current.identity)
                _ = try submissionJournal.loadPending(expected: submission)
            }
            if operation.action == .verifyRecipeModel {
                let reference = operation.payload.filter { ["recipe_id", "revision"].contains($0.key) }
                let preview: ModelValidationPlan = try await client.call("recipes.model.preview", operation.payload.filter { ["recipe_id", "revision", "runtime_task_id"].contains($0.key) })
                let recipe: ModelRecipe = try await client.call("recipes.get", reference)
                try operation.validateModelPreview(preview, recipe: recipe)
                guard session == controlGeneration else { throw ValidationError("GPU预览复核期间连接已变化") }
                try operation.validateForRetry(identity: current.identity)
                _ = try submissionJournal.loadPending(expected: submission)
            }
            try submissionJournal.confirmPendingDurable(submission)
            let task: ManagedTask = try await client.call("tasks.submit", submission.parameters)
            try await acceptedSubmission(submission, task: task, identity: current.identity, session: session)
            return true
        } catch {
            submissionNotice = "提交结果仍待确认，已保留原请求：" + error.localizedDescription
            return false
        }
    }

    func withdrawPendingSubmission(expected: PendingSubmission) async {
        guard !submissionInFlight else { return }
        reloadPendingSubmission()
        guard let submission = pendingSubmission, submissionStorageError == nil else { return }
        guard expected == submission else { submissionNotice = "提交记录已变化，请重新核对待确认操作"; return }
        submissionInFlight = true; defer { submissionInFlight = false }
        let session = controlGeneration
        do {
            guard submission.matchesController(try management().node) else { throw ValidationError("请切回原协调节点处理这次提交") }
            let client = ManagementClient(node: submission.controller)
            let current: ControllerCapabilities = try await client.call("system.capabilities")
            guard session == controlGeneration, submission.permitsWithdrawal(current) else { throw ValidationError("当前身份或记录不能安全撤销，请先查询原任务") }
            if case .operation(let operation) = submission, let namespace = operation.action.recoveryNamespace {
                let result: RuntimeRecoveryLookup = try await client.call(namespace + ".recovery.withdraw", operation.parameters)
                try result.validate(operation: operation)
                if let receipt = result.recovery { try await acceptedRuntimeRecovery(submission, receipt: receipt, session: session) }
                else {
                    guard result.withdrawn else { throw ValidationError("原恢复请求撤销未确认") }
                    submissionNotice = "尚未受理的原恢复请求已撤销；迟到请求不会执行" + clearResolvedSubmission(submission)
                }
                return
            }
            let result: SubmissionWithdrawal = try await client.call("tasks.withdraw", submission.parameters)
            if let task = result.task {
                guard !result.withdrawn else { throw ValidationError("撤销回执相互矛盾，已保留原请求") }
                try await acceptedSubmission(submission, task: task, identity: current.identity, session: session)
                submissionNotice = (submissionNotice ?? "原请求已经受理") + "；本操作未取消已受理任务"
            } else {
                guard result.withdrawn else { throw ValidationError("撤销结果未确认，已保留原请求") }
                let cleanup = clearResolvedSubmission(submission)
                submissionNotice = "未受理请求已撤销；原编号的迟到提交不会执行，可重新检查配置或运行目标" + cleanup
            }
        } catch { submissionNotice = "撤销尚未确认，已保留原请求：" + error.localizedDescription }
    }

    func importConfig() {
        let panel = NSOpenPanel(); panel.allowedContentTypes = [.json]; panel.canChooseDirectories = false
        guard panel.runModal() == .OK, let url = panel.url else { return }
        do { try save(ConnectionConfig.decode(Data(contentsOf: url))) }
        catch { message = "导入失败：" + error.localizedDescription }
    }

    func resourceHistory(node: NodeConnection, from: Date, to: Date) async throws -> [ResourcePoint] {
        guard let cache = resourceCache else { throw ValidationError("本机资源历史缓存不可用；实时采样继续显示") }
        let key = try ResourcePoint.connectionKey(node)
        let points = try await Task.detached(priority: .utility) { try cache.query(node: node, from: from.timeIntervalSince1970, to: to.timeIntervalSince1970) }.value
        guard let current = config.nodes.first(where: { $0.id == node.id }), try ResourcePoint.connectionKey(current) == key else { throw ValidationError("设备连接已变化，请重新读取资源历史") }
        return points
    }

    private func queueResourceHistory(_ points: [ResourcePoint]) {
        guard let cache = resourceCache else { return }
        do {
            if try resourceWrites.enqueue(points, activeNodes: config.nodes) {
                resourceHistoryNotice = "历史缓存繁忙，待写观察已合并为各设备最新一条；中间缺口未补造。"
            }
        } catch { resourceHistoryError = error.localizedDescription; return }
        guard resourceWriter == nil else { return }
        resourceWriter = Task { [weak self] in
            while let self {
                let batch = self.resourceWrites.drain()
                if batch.isEmpty { self.resourceWriter = nil; return }
                do {
                    try await Task.detached(priority: .utility) {
                        for point in batch { try cache.append(point, now: Date().timeIntervalSince1970) }
                    }.value
                    self.resourceHistoryRevision += 1; self.resourceHistoryError = nil
                } catch { self.resourceHistoryError = "本机资源历史未能保存：" + error.localizedDescription }
            }
        }
    }

    func startMonitoring() {
        guard !monitoringStarted else { return }
        monitoringStarted = true
        diagnosticWork.start()
        backupWork.start()
        alertNotifications.start()
        resourceMonitor = Task { [weak self] in
            while !Task.isCancelled, self != nil {
                self?.updateMenuBarSummary()
                self?.pumpSampling()
                do { try await Task.sleep(nanoseconds: 1_000_000_000) } catch { return }
            }
        }
        controlMonitor = Task { [weak self] in
            while !Task.isCancelled, self != nil {
                await self?.refreshControl()
                do { try await Task.sleep(nanoseconds: 10_000_000_000) } catch { return }
            }
        }
    }

    func stopMonitoring() {
        monitoringStarted = false
        diagnosticWork.stop()
        backupWork.stop()
        alertNotifications.stop()
        resourceMonitor?.cancel(); resourceMonitor = nil
        controlMonitor?.cancel(); controlMonitor = nil
        for task in samplingTasks.values { task.cancel() }
    }

    func shutdownMonitoring() async {
        let monitors = [resourceMonitor,controlMonitor].compactMap { $0 }
        let notifications = alertNotifications.stop()
        let diagnostics = diagnosticWork.stop()
        let backup = backupWork.stop()
        let samples = Array(samplingTasks.values)
        stopMonitoring()
        await SSHConnectionLifecycle.shutdown()
        for task in monitors+samples { await task.value }
        for task in notifications { await task.value }
        await diagnostics?.value
        await backup?.value
    }

    func performDiagnosticWork(_ operation: @escaping @MainActor () async -> Void) async -> Bool {
        await diagnosticWork.perform(operation)
    }

    func refresh(force: Bool = false) async { pumpSampling(force: force) }

    private func updateMenuBarSummary() {
        let now = Date()
        let fresh = config.nodes.filter { readings[$0.id]?.health(at: now) == .fresh }.count
        if fresh != menuBarFreshCount { menuBarFreshCount = fresh }
    }

    private func publishSamplingState() {
        let states = samplingSchedule.states
        if states != samplingStates { samplingStates = states }
        let active = samplingSchedule.activeCount > 0
        if refreshing != active { refreshing = active }
    }

    private func pumpSampling(force: Bool = false) {
        guard monitoringStarted, !config.nodes.isEmpty else { return }
        do {
            if samplingProgram == nil {
                guard let url = Bundle.main.url(forResource: "readonly_probe", withExtension: "py") else { throw ValidationError("应用缺少只读探针资源，请重新打包") }
                samplingProgram = try String(contentsOf: url, encoding: .utf8)
            }
            guard let program = samplingProgram else { return }
            let leases = try samplingSchedule.start(now: ProcessInfo.processInfo.systemUptime, force: force)
            publishSamplingState()
            for lease in leases {
                samplingTasks[lease.id] = Task.detached(priority: .utility) { [weak self] in
                    let sample: DeviceSample?, failure: String?, cancelled: Bool
                    do { sample = try await ReadOnlySampler.sample(node: lease.node, program: program); failure = nil; cancelled = Task.isCancelled }
                    catch { sample = nil; cancelled = error is CancellationError || Task.isCancelled; failure = cancelled ? nil : error.localizedDescription }
                    let received = Date()
                    await self?.finishSampling(lease, sample: sample, failure: failure, cancelled: cancelled, received: received)
                }
            }
        } catch { message = error.localizedDescription }
    }

    private func finishSampling(_ lease: SamplingLease, sample: DeviceSample?, failure: String?, cancelled: Bool, received: Date) {
        defer { if monitoringStarted { updateMenuBarSummary(); pumpSampling() } }
        samplingTasks.removeValue(forKey: lease.id)
        do {
            let now = ProcessInfo.processInfo.systemUptime
            let accepted = try cancelled ? samplingSchedule.cancel(lease, now: now) : samplingSchedule.finish(lease, succeeded: sample?.online == true && failure == nil, now: now)
            publishSamplingState()
            guard accepted, monitoringStarted, !cancelled else { return }
            let id = lease.node.id, previous = readings[lease.node.id]?.sample
            let rate = sample?.cpuPoint.flatMap { CPURate.percent(previous: previous?.cpuPoint, current: $0) }
            let network = sample?.networkPoint.map { NetworkRates.calculate(previous: previous?.networkPoint, current: $0) } ?? [:]
            readings[id] = NodeReading(id: id, sample: sample, receivedAt: sample == nil ? readings[id]?.receivedAt : received, cpuPercent: rate, networkRates: network, error: failure)
            do {
                let point = try ResourcePoint.capture(node: lease.node, sample: sample, previous: previous, receivedAt: received.timeIntervalSince1970)
                queueResourceHistory([point])
            } catch { resourceHistoryError = "本机资源历史未能保存：" + error.localizedDescription }
        } catch { message = error.localizedDescription }
    }
}
