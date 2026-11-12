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
    var error: String?
}

@MainActor
final class AppStore: ObservableObject {
    @Published var config = ConnectionConfig()
    @Published var readings: [String: NodeReading] = [:]
    @Published var refreshing = false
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
    @Published private(set) var pendingMode: ModeSubmission?
    @Published private(set) var modeSubmitting = false
    @Published private(set) var submissionStorageError: String?
    @Published var submissionNotice: String?
    @Published private(set) var controlGeneration = UUID()
    private let directory: URL
    var connectionURL: URL { directory.appendingPathComponent("connections.local.json") }
    private var submissionJournal: SubmissionJournal { SubmissionJournal(directory: directory) }

    init() {
        directory = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0].appendingPathComponent("SparkManager", isDirectory: true)
        do {
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            if FileManager.default.fileExists(atPath: connectionURL.path) { config = try ConnectionConfig.decode(Data(contentsOf: connectionURL)) }
        } catch { message = "连接配置未能读取：" + error.localizedDescription }
        reloadPendingMode()
    }

    func save(_ proposed: ConnectionConfig) throws {
        let data = try proposed.encoded()
        try data.write(to: connectionURL, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: connectionURL.path)
        let unchanged = proposed.unchangedNodeIDs(comparedTo: config)
        let previousController = config.nodes.first { $0.id == config.controllerNodeId }
        let nextController = proposed.nodes.first { $0.id == proposed.controllerNodeId }
        if previousController != nextController {
            controlGeneration = UUID(); capabilities = nil; modes = []; tasks = []; serviceCatalog = nil; controlError = nil
            modelInventory = nil; inventoryRefreshing = false; inventoryError = nil
            recipes = []; recipesRefreshing = false; recipesError = nil; recipesReceivedAt = nil
        }
        config = proposed
        readings = readings.filter { id, _ in unchanged.contains(id) }
        message = nil
    }

    func management() throws -> ManagementClient {
        guard let node = config.nodes.first(where: { $0.id == config.controllerNodeId }) else {
            throw ValidationError("请先登记并选择管理协调节点")
        }
        return ManagementClient(node: node)
    }

    func refreshControl() async {
        guard !controlRefreshing, !config.nodes.isEmpty else { return }
        reloadPendingMode()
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

    func saveMode(name: String, description: String, scope: [String], desired: [String: String], editing: ModeRevision?, catalogRevision: Int?) async throws {
        let generation = controlGeneration
        let document: [String: RPCValue] = ["name": .string(name), "description": .string(description),
                                          "scope": .array(scope.map(RPCValue.string)),
                                          "desired": .object(desired.mapValues(RPCValue.string))]
        var params: [String: RPCValue] = ["document": .object(document)]
        if let catalogRevision { params["catalog_revision"] = .int(catalogRevision) }
        if let editing { params["mode_id"] = .string(editing.id); params["expected_revision"] = .int(editing.revision) }
        let _: ModeRevision = try await management().call("modes.save", params)
        guard generation == controlGeneration else { throw ValidationError("连接已切换，请回到原协调节点核对保存结果") }
        await refreshControl()
    }

    func cloneMode(_ mode: ModeRevision) async {
        let generation = controlGeneration
        do {
            let _: ModeRevision = try await management().call("modes.clone", ["mode_id": .string(mode.id), "revision": .int(mode.revision), "name": .string(String(mode.name.prefix(72)) + " 副本")])
            guard generation == controlGeneration else { return }
            await refreshControl()
        } catch { if generation == controlGeneration { controlError = error.localizedDescription } }
    }

    func archiveMode(_ mode: ModeRevision) async {
        let generation = controlGeneration
        do {
            let _: RPCValue = try await management().call("modes.archive", ["mode_id": .string(mode.id)])
            guard generation == controlGeneration else { return }
            await refreshControl()
        } catch { if generation == controlGeneration { controlError = error.localizedDescription } }
    }

    func inspectController() async {
        let generation = controlGeneration
        do {
            let _: ManagedTask = try await management().call("tasks.submit", ["key": .string(UUID().uuidString), "action": .string("inspect"), "payload": .object([:])])
            guard generation == controlGeneration else { return }
            await refreshControl()
        } catch { if generation == controlGeneration { controlError = error.localizedDescription } }
    }

    func cancelTask(_ task: ManagedTask) async {
        let generation = controlGeneration
        do {
            let _: ManagedTask = try await management().call("tasks.cancel", ["task_id": .string(task.id)])
            guard generation == controlGeneration else { return }
            await refreshControl()
        } catch { if generation == controlGeneration { controlError = error.localizedDescription } }
    }

    func reloadPendingMode() {
        do { pendingMode = try submissionJournal.load(); submissionStorageError = nil }
        catch { submissionStorageError = "待确认提交记录无法读取，已阻止新提交：" + error.localizedDescription }
    }

    func applyMode(_ mode: ModeRevision, plan: ModePlan, controller: NodeConnection, receivedAt: Date, connectionGeneration: UUID) async -> Bool {
        guard !modeSubmitting else { return false }
        reloadPendingMode()
        do {
            guard pendingMode == nil, submissionStorageError == nil else { throw ValidationError("请先处理已有待确认提交") }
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
            try submissionJournal.save(submission); pendingMode = submission
        } catch {
            reloadPendingMode(); submissionNotice = "尚未发送模式提交：" + error.localizedDescription
            return false
        }
        return await resolvePendingMode(allowSubmit: true)
    }

    private func clearResolvedSubmission(_ submission: ModeSubmission) -> String {
        do { try submissionJournal.clear(key: submission.key); reloadPendingMode(); return "" }
        catch { reloadPendingMode(); return "；本地记录清理未确认：" + error.localizedDescription }
    }

    private func acceptedSubmission(_ submission: ModeSubmission, task: ManagedTask, session: UUID) async throws {
        try submission.validateAccepted(task)
        let cleanup = clearResolvedSubmission(submission)
        submissionNotice = "协调节点已受理任务，可在任务中心查看进度" + cleanup
        if session == controlGeneration { await refreshControl() }
        else { submissionNotice = "原协调节点已受理任务，请切回“" + submission.controller.label + "”查看进度" + cleanup }
    }

    @discardableResult
    func resolvePendingMode(allowSubmit: Bool = false) async -> Bool {
        guard !modeSubmitting else { return false }
        reloadPendingMode()
        guard let submission = pendingMode, submissionStorageError == nil else { return false }
        modeSubmitting = true; defer { modeSubmitting = false }
        let session = controlGeneration
        do {
            guard submission.matchesController(try management().node) else { throw ValidationError("请切回原协调节点处理这次提交") }
            let client = ManagementClient(node: submission.controller)
            let found: TaskLookup = try await client.call("tasks.find", ["key": .string(submission.key)])
            if let task = found.task { try await acceptedSubmission(submission, task: task, session: session); return true }
            guard allowSubmit else {
                submissionNotice = "尚未找到已受理任务；可重试原请求，或撤销未受理提交。查询结果不代表迟到请求已经停止。"
                return false
            }
            guard session == controlGeneration, capabilities?.executeModes == true, capabilities?.controlGeneration == submission.controlGeneration else {
                throw ValidationError("当前控制状态或连接已变化；请查询原任务或撤销未受理提交")
            }
            try submission.validateForRetry(); try submissionJournal.save(submission)
            let task: ManagedTask = try await client.call("tasks.submit", submission.parameters)
            try await acceptedSubmission(submission, task: task, session: session)
            return true
        } catch {
            submissionNotice = "提交结果仍待确认，已保留原请求：" + error.localizedDescription
            return false
        }
    }

    func withdrawPendingMode() async {
        guard !modeSubmitting else { return }
        reloadPendingMode()
        guard let submission = pendingMode, submissionStorageError == nil else { return }
        modeSubmitting = true; defer { modeSubmitting = false }
        let session = controlGeneration
        do {
            guard submission.matchesController(try management().node) else { throw ValidationError("请切回原协调节点处理这次提交") }
            let result: SubmissionWithdrawal = try await ManagementClient(node: submission.controller).call("tasks.withdraw", submission.parameters)
            if let task = result.task {
                guard !result.withdrawn else { throw ValidationError("撤销回执相互矛盾，已保留原请求") }
                try await acceptedSubmission(submission, task: task, session: session)
                submissionNotice = (submissionNotice ?? "原请求已经受理") + "；本操作未取消已受理任务"
            } else {
                guard result.withdrawn else { throw ValidationError("撤销结果未确认，已保留原请求") }
                let cleanup = clearResolvedSubmission(submission)
                submissionNotice = "未受理请求已撤销；原编号的迟到提交不会执行，可重新检查模式" + cleanup
            }
        } catch { submissionNotice = "撤销尚未确认，已保留原请求：" + error.localizedDescription }
    }

    func importConfig() {
        let panel = NSOpenPanel(); panel.allowedContentTypes = [.json]; panel.canChooseDirectories = false
        guard panel.runModal() == .OK, let url = panel.url else { return }
        do { try save(ConnectionConfig.decode(Data(contentsOf: url))) }
        catch { message = "导入失败：" + error.localizedDescription }
    }

    func refresh() async {
        guard !refreshing else { return }
        refreshing = true; defer { refreshing = false }
        let nodes = config.nodes
        do {
            guard let url = Bundle.main.url(forResource: "readonly_probe", withExtension: "py") else { throw ValidationError("应用缺少只读探针资源，请重新打包") }
            let program = try String(contentsOf: url, encoding: .utf8)
            await withTaskGroup(of: (String, DeviceSample?, String?).self) { group in
                for node in nodes {
                    group.addTask {
                        do { return (node.id, try await ReadOnlySampler.sample(node: node, program: program), nil) }
                        catch { return (node.id, nil, error.localizedDescription) }
                    }
                }
                for await (id, sample, error) in group {
                    // 编辑连接期间返回的旧样本不能覆盖新目标。
                    guard config.nodes.first(where: { $0.id == id }) == nodes.first(where: { $0.id == id }) else { continue }
                    let previous = readings[id]?.sample?.cpuPoint
                    let rate = sample?.cpuPoint.flatMap { CPURate.percent(previous: previous, current: $0) }
                    readings[id] = NodeReading(id: id, sample: sample, receivedAt: sample == nil ? readings[id]?.receivedAt : Date(), cpuPercent: rate, error: error)
                }
            }
        } catch { message = error.localizedDescription }
    }
}
