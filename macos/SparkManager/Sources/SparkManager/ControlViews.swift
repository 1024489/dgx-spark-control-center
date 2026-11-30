import SwiftUI
import Combine
import UniformTypeIdentifiers
import SparkCore

private typealias ControlState<Value> = SwiftUI.State<Value>

func taskStatus(_ value: String) -> String {
    TaskStatusText.label(value)
}

struct ModeListView: View {
    @EnvironmentObject var store: AppStore
    @ControlState private var editing: ModeRevision?
    @ControlState private var newMode = false
    @ControlState private var preview: ModeReview?
    @ControlState private var previewError: String?
    @ControlState private var checking = false
    @ControlState private var history: ModeHistoryReview?
    @ControlState private var recoveryApproval: RecoveryModeApprovalReview?
    @ControlState private var importingTemplate = false
    @ControlState private var importContext: ModeTransferImportContext?
    @ControlState private var importReview: ModeTransferImportReview?
    @ControlState private var exportReview: ModeTransferExportReview?
    @ControlState private var transferError: String?
    private let timer = Timer.publish(every: 2, on: .main, in: .common).autoconnect()
    private var appliedMode: ModeApplicationStatus? { ModeApplicationStatus.latest(from: store.tasks) }
    private var switchActivity: ModeSwitchActivity? { ModeSwitchActivity.latest(from: store.tasks) }
    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack {
                Text("模式是可调整的运行配置；保存模板后，需单独检查和应用。").foregroundStyle(.secondary)
                Spacer()
                Button("导入模板…") {
                    do { importContext = try ModeTransferImportContext(store: store); transferError = nil; importingTemplate = true }
                    catch { transferError = error.localizedDescription }
                }.disabled(store.capabilities?.allowsModeConfiguration(.modeSave) != true)
                    .accessibilityLabel("导入匿名模式模板").accessibilityIdentifier("mode.import")
                Button("新建模式") { newMode = true }.disabled(store.capabilities?.allowsModeConfiguration(.modeSave) != true)
            }
            if let transferError { Text(transferError).foregroundStyle(.orange).textSelection(.enabled) }
            if let error = store.controlError { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            if let activity = switchActivity {
                let name = store.modes.first(where: { $0.id == activity.modeID })?.name ?? activity.modeID
                if activity.isActive {
                    GroupBox("模式切换中") {
                        VStack(alignment: .leading, spacing: 6) {
                            HStack(spacing: 10) {
                                ProgressView().controlSize(.small)
                                Text(name + " · " + activity.phaseText).font(.headline)
                            }
                            Text("切换期间暂停新增受管问答和视频请求，等待已有任务排空后按依赖启停服务并验证；这里每 2 秒自动刷新，任务 " + activity.taskID + "。").font(.footnote).foregroundStyle(.secondary).textSelection(.enabled)
                        }.frame(maxWidth: .infinity, alignment: .leading).padding(8)
                    }.accessibilityIdentifier("mode.switch.progress")
                } else if activity.status != "succeeded" {
                    GroupBox("最近一次切换未成功") {
                        VStack(alignment: .leading, spacing: 6) {
                            Text(name + " · " + activity.phaseText).font(.headline).foregroundStyle(.orange)
                            Text("设备保持切换前的运行状态或部分回滚；请到任务中心打开任务 " + activity.taskID + " 查看逐步记录，处理后可重新检查并应用。").font(.footnote).foregroundStyle(.secondary).textSelection(.enabled)
                        }.frame(maxWidth: .infinity, alignment: .leading).padding(8)
                    }.accessibilityIdentifier("mode.switch.failed")
                }
            }
            if let current = appliedMode {
                let name = store.modes.first(where: { $0.id == current.modeID })?.name ?? current.modeID
                GroupBox("当前运行") {
                    VStack(alignment: .leading, spacing: 6) {
                        HStack(spacing: 8) {
                            Text(name + " · 修订 " + String(current.revision)).font(.headline)
                            Text(Date(timeIntervalSince1970: current.appliedAt).formatted(date: .abbreviated, time: .standard)).font(.caption).foregroundStyle(.secondary)
                        }
                        Text("按最近一次成功应用的任务推断（任务 " + current.taskID + "）；设备实际状态以采样为准，维护或手工操作可能已改变。").font(.footnote).foregroundStyle(.secondary).textSelection(.enabled)
                    }.frame(maxWidth: .infinity, alignment: .leading).padding(8)
                }.accessibilityIdentifier("mode.current")
            } else if store.capabilities != nil {
                Text("尚无成功应用记录，当前运行模式未知；保存模板不会改变设备运行。").font(.footnote).foregroundStyle(.secondary).accessibilityIdentifier("mode.current.unknown")
            }
            if store.modes.isEmpty { ContentUnavailableView("尚无模式模板", systemImage: "rectangle.3.group", description: Text("连接管理服务后，可以创建或复制配置模板。已有运行服务不会自动导入或变更。")) }
            ForEach(store.modes.filter { store.matchesSearch(.mode, objectId: $0.id) }) { mode in
                VStack(alignment: .leading, spacing: 12) {
                    HStack { Text(mode.name).font(.title3.bold()); Text("修订 \(mode.revision)").font(.caption).foregroundStyle(.secondary)
                        if let current = appliedMode, current.modeID == mode.id {
                            Text(current.revision == mode.revision ? "当前运行" : "当前 · 修订\(current.revision)").font(.caption.weight(.semibold)).padding(.horizontal, 6).padding(.vertical, 2).background(Color.green.opacity(0.15), in: Capsule()).foregroundStyle(.green)
                        }
                        Spacer(); Text("配置模板").font(.caption) }
                    if let revision = mode.catalogRevision {
                        Text("绑定服务目录修订 \(revision)" + (store.serviceCatalog?.registryRevision.map { $0 != revision ? " · 目录已更新，需重新检查" : "" } ?? "")).font(.caption).foregroundStyle(.secondary)
                    } else { Text("尚未绑定服务目录").font(.caption).foregroundStyle(.secondary) }
                    if !mode.description.isEmpty { Text(mode.description).foregroundStyle(.secondary) }
                    ForEach(mode.desired.keys.sorted(), id: \.self) { key in
                        HStack { Text(store.serviceCatalog?.services[key]?.label ?? key); Spacer(); Text(mode.desired[key] == "running" ? "运行" : "停止").foregroundStyle(.secondary) }
                    }
                    Text("设备范围：" + mode.scope.joined(separator: "、")).font(.caption).foregroundStyle(.secondary)
                    HStack {
                        Button("编辑") { editing = mode }.disabled(store.capabilities?.allowsModeConfiguration(.modeSave) != true)
                            .accessibilityLabel("编辑模式：\(mode.name)，修订\(mode.revision)").accessibilityIdentifier("mode." + mode.id + ".edit")
                        Button("复制") { let generation = store.controlGeneration; Task { await store.cloneMode(mode, generation: generation) } }.disabled(store.capabilities?.allowsModeConfiguration(.modeClone) != true)
                            .accessibilityLabel("复制模式：\(mode.name)，修订\(mode.revision)").accessibilityIdentifier("mode." + mode.id + ".copy")
                        Button("恢复批准…") {
                            do {
                                guard let identity = store.capabilities?.identity else { throw ValidationError("管理身份未知") }
                                recoveryApproval = RecoveryModeApprovalReview(mode: mode, controller: try store.management().node, identity: identity, generation: store.controlGeneration)
                            } catch { previewError = error.localizedDescription }
                        }.disabled(store.capabilities?.recoveryModeApprovalRead != true || store.capabilities?.recoveryModeApprovalProtocol != 2)
                            .accessibilityLabel("维护恢复批准：\(mode.name)，修订\(mode.revision)").accessibilityIdentifier("mode." + mode.id + ".recoveryApproval")
                        Button("历史与差异") { history = ModeHistoryReview(mode: mode, connectionGeneration: store.controlGeneration) }
                            .accessibilityLabel("模式历史与差异：\(mode.name)，修订\(mode.revision)").accessibilityIdentifier("mode." + mode.id + ".history")
                        Button("导出模板…") {
                            do { exportReview = try ModeTransferExportReview(mode: mode, store: store); transferError = nil }
                            catch { transferError = error.localizedDescription }
                        }.accessibilityLabel("导出匿名模式模板：\(mode.name)，修订\(mode.revision)").accessibilityIdentifier("mode." + mode.id + ".export")
                        Button("检查变更") {
                            guard !checking else { return }
                            checking = true
                            let generation = store.controlGeneration
                            Task {
                                defer { checking = false }
                                do {
                                    let client = try store.management()
                                    let result: ModePlan = try await client.call("modes.preflight", ["mode_id": .string(mode.id), "revision": .int(mode.revision)])
                                    guard generation == store.controlGeneration else { return }
                                    preview = ModeReview(mode: mode, plan: result, controller: client.node, connectionGeneration: generation, receivedAt: Date()); previewError = nil
                                }
                                catch {
                                    guard generation == store.controlGeneration else { return }
                                    preview = nil; previewError = error.localizedDescription
                                }
                            }
                        }.disabled(store.capabilities == nil || checking)
                            .accessibilityLabel("检查模式变更：\(mode.name)，修订\(mode.revision)").accessibilityIdentifier("mode." + mode.id + ".preflight")
                        Spacer()
                        Button("归档", role: .destructive) { let generation = store.controlGeneration; Task { await store.archiveMode(mode, generation: generation) } }.disabled(store.capabilities?.allowsModeConfiguration(.modeArchive) != true)
                            .accessibilityLabel("归档模式：\(mode.name)，修订\(mode.revision)").accessibilityIdentifier("mode." + mode.id + ".archive")
                    }
                }.padding(20).background(.background, in: RoundedRectangle(cornerRadius: 14))
            }
            if let error = previewError { Text("检查未通过：" + error).foregroundStyle(.orange) }
            if checking { ProgressView("正在检查实际状态与影响…") }
            if store.capabilities?.allowsModeConfiguration(.modeSave) != true { Text("当前管理组件未提供持久模式配置任务或编辑权限，配置只读；升级并核对能力后可编辑。").font(.callout).foregroundStyle(.secondary) }
            if store.capabilities?.executeModes != true { Text(store.capabilities?.controlMessage ?? "当前管理服务可管理模板和诊断任务，模型切换尚未接管。").font(.callout).foregroundStyle(.secondary) }
        }
        .sheet(isPresented: $newMode) { ModeEditor(editing: nil).environmentObject(store) }
        .sheet(item: $editing) { mode in ModeEditor(editing: mode).environmentObject(store) }
        .sheet(item: $preview) { review in ModeReviewView(review: review).environmentObject(store) }
        .sheet(item: $history) { review in ModeHistoryView(review: review).environmentObject(store) }
        .sheet(item: $recoveryApproval) { review in RecoveryModeApprovalView(review: review).environmentObject(store) }
        .sheet(item: $importReview) { review in ModeTransferImportView(review: review).environmentObject(store) }
        .sheet(item: $exportReview) { review in ModeTransferExportView(review: review).environmentObject(store) }
        .onReceive(timer) { _ in
            if let activity = switchActivity, activity.isActive, !store.controlRefreshing { Task { await store.refreshControl() } }
        }
        .fileImporter(isPresented: $importingTemplate, allowedContentTypes: [.json]) { result in
            defer { importContext = nil }
            switch result {
            case .success(let url):
                do {
                    guard let importContext, importContext.matches(store) else { throw ValidationError("原导入连接、身份或目录已变化，请重新选择文件") }
                    importReview = try ModeTransferImportReview(url: url, context: importContext); transferError = nil
                } catch { transferError = error.localizedDescription }
            case .failure(let error): transferError = error.localizedDescription
            }
        }
    }
}

struct ServiceTarget: Identifiable {
    var id = UUID()
    var service: String
    var state: String
}

struct ModeEditor: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) var dismiss
    let editing: ModeRevision?
    let restoring: ModeRevision?
    @ControlState private var name = ""
    @ControlState private var description = ""
    @ControlState private var scope = Set<String>()
    @ControlState private var targets: [ServiceTarget] = []
    @ControlState private var error: String?
    @ControlState private var session: UUID?
    @ControlState private var saving = false
    @ControlState private var catalog: ServiceCatalog?
    @ControlState private var prepared: ModeDraft?

    init(editing: ModeRevision?, restoring: ModeRevision? = nil) {
        self.editing = editing; self.restoring = restoring
    }
    var deviceIDs: [String] {
        if let catalog, catalog.registryRevision != nil { return catalog.nodes.keys.filter { catalog.nodes[$0]?.role == "spark" }.sorted() }
        return store.config.nodes.map(\.id)
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            Text(editing == nil ? "新建模式" : "创建新修订").font(.title2.bold())
            if let restoring, let editing {
                Text("取自修订\(restoring.revision)，在当前修订\(editing.revision)之后保存新修订；历史记录保留，保存不切换设备。").font(.callout).foregroundStyle(.secondary)
            }
            TextField("模式名称", text: $name)
            TextField("用途说明", text: $description)
            Text("作用设备").font(.headline)
            ForEach(deviceIDs, id: \.self) { id in
                Toggle(catalog?.nodes[id]?.label ?? store.config.nodes.first(where: { $0.id == id })?.label ?? id, isOn: Binding(get: { scope.contains(id) }, set: { value in if value { scope.insert(id) } else { scope.remove(id) } }))
            }
            HStack { Text("服务目标").font(.headline); Spacer(); Button("添加服务") { targets.append(ServiceTarget(service: "", state: "running")) } }
            ScrollView {
                VStack(spacing: 10) {
                    ForEach($targets) { $target in
                        HStack {
                            if let catalog, catalog.registryRevision != nil {
                                Picker("服务", selection: $target.service) {
                                    Text("请选择服务").tag("")
                                    if !target.service.isEmpty, catalog.services[target.service] == nil { Text("未登记：" + target.service).tag(target.service) }
                                    ForEach(catalog.services.keys.sorted(), id: \.self) { id in Text(catalog.services[id]!.label).tag(id) }
                                }.labelsHidden()
                            } else { TextField("服务登记 ID", text: $target.service) }
                            Picker("目标", selection: $target.state) {
                                Text("运行").tag("running")
                                if catalog?.services[target.service]?.protected != true { Text("停止").tag("stopped") }
                            }.labelsHidden().frame(width: 90)
                            Button { targets.removeAll { $0.id == target.id } } label: { Image(systemName: "minus.circle") }.help("移除此目标")
                        }
                        .onChange(of: target.service, initial: true) { _, id in
                            if catalog?.services[id]?.protected == true { target.state = "running" }
                        }
                    }
                }
            }.frame(minHeight: 100, maxHeight: 220)
            Text("保存只创建配置修订。服务须先登记且通过能力、依赖和资源检查，才能应用。").font(.caption).foregroundStyle(.secondary)
            if let revision = catalog?.registryRevision { Text("使用服务目录修订 \(revision)").font(.caption).foregroundStyle(.secondary) }
            else { Text("管理服务尚未提供已登记服务，可先保存模板；实际应用前仍需完成登记和检查。").font(.caption).foregroundStyle(.secondary) }
            if let error { Text(error).foregroundStyle(.orange) }
            HStack {
                Spacer(); Button("取消") { dismiss() }.disabled(saving)
                Button(saving ? "保存中…" : "保存配置") {
                    Task {
                        saving = true; defer { saving = false }
                        do {
                            guard session == store.controlGeneration else { throw ValidationError("管理连接已切换，请重新打开模式编辑") }
                            guard let prepared, store.capabilities?.allowsModeConfiguration(.modeSave) == true else { throw ValidationError("当前草稿或持久配置编辑能力已不可用，请重新读取") }
                            guard store.serviceCatalog?.registryRevision == catalog?.registryRevision else { throw ValidationError("登记目录已变化，请重新读取后编辑") }
                            if let editing {
                                guard store.modes.first(where: { $0.id == editing.id })?.revision == editing.revision else { throw ValidationError("模式已更新或归档，请重新读取后编辑") }
                            }
                            let names = targets.map { $0.service.trimmingCharacters(in: .whitespaces) }
                            guard !names.isEmpty, !names.contains(""), Set(names).count == names.count else { throw ValidationError("服务目标不能为空或重复") }
                            let desired = Dictionary(uniqueKeysWithValues: zip(names, targets.map(\.state)))
                            let draft = prepared.updating(name: name, description: description, scope: scope.sorted(), desired: desired)
                            try await store.saveMode(draft, editing: editing, catalog: catalog)
                            dismiss()
                        } catch { self.error = error.localizedDescription }
                    }
                }.disabled(saving || prepared == nil || store.capabilities?.allowsModeConfiguration(.modeSave) != true).keyboardShortcut(.defaultAction)
            }
        }.padding(24).frame(width: 580)
        .onAppear {
            catalog = store.serviceCatalog
            session = store.controlGeneration
            do {
                let draft: ModeDraft
                if let restoring {
                    guard let editing, let catalog else { throw ValidationError("恢复草稿需要当前模式和登记目录") }
                    draft = try ModeDraft(restoring: restoring, current: editing, catalog: catalog)
                } else {
                    try editing?.validateEditable()
                    draft = ModeDraft(name: editing?.name ?? "", description: editing?.description ?? "", scope: editing?.scope ?? deviceIDs, desired: editing?.desired ?? [:])
                }
                prepared = draft; name = draft.name; description = draft.description; scope = Set(draft.scope)
                targets = draft.desired.keys.sorted().map { ServiceTarget(service: $0, state: draft.desired[$0] ?? "running") }
                if targets.isEmpty { targets = [ServiceTarget(service: "", state: "running")] }
            } catch { prepared = nil; self.error = error.localizedDescription }
        }
    }
}

struct TaskListView: View {
    @EnvironmentObject var store: AppStore
    @ControlState private var selected: ManagedTask?
    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack {
                Text("任务由协调节点独立执行，关闭 Mac 窗口不会取消已受理任务。").foregroundStyle(.secondary)
                Spacer(); Button("运行只读诊断") { Task { await store.inspectController() } }.disabled(store.capabilities?.inspect != true)
            }
            ScheduleConsoleView().environmentObject(store)
            if let error = store.controlError { Text(error).foregroundStyle(.orange) }
            if store.tasks.isEmpty { ContentUnavailableView("暂无任务", systemImage: "checklist", description: Text("已受理的操作及执行结果将在这里保留。")) }
            ForEach(store.tasks.filter { store.matchesSearch(.task, objectId: $0.id) }) { task in
                HStack {
                    VStack(alignment: .leading, spacing: 6) {
                        Text(task.displayName).font(.headline)
                        Text(Date(timeIntervalSince1970: task.createdAt).formatted(date: .abbreviated, time: .standard)).font(.caption).foregroundStyle(.secondary)
                    }
                    Spacer(); Text(taskStatus(task.status)).font(.callout)
                    Button("查看进度") { selected = task }
                    if task.canRequestCancel && !["download_model", "maintain_power", "migrate_ingress", "migrate_ingress_successor", "recover_ingress"].contains(task.action) {
                        Button("请求取消") { Task { await store.cancelTask(task) } }
                    }
                }.padding(18).background(.background, in: RoundedRectangle(cornerRadius: 12))
            }
        }.sheet(item: $selected) { task in TaskDetails(task: task).environmentObject(store) }
    }
}

struct TaskDetails: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) var dismiss
    let task: ManagedTask
    @ControlState private var events: [TaskEvent] = []
    @ControlState private var result: String?
    @ControlState private var configurationResult: ModeConfigurationOutcome?
    @ControlState private var backupResult: BackupTaskOutcome?
    @ControlState private var storageResult: StorageCleanupOutcome?
    @ControlState private var scheduleResult: ScheduleConfigurationOutcome?
    @ControlState private var registryResult: RegistryConfigurationOutcome?
    @ControlState private var alertResult: AlertOperationOutcome?
    @ControlState private var weightResult: WeightCheckResult?
    @ControlState private var weightResultLoaded = false
    @ControlState private var assessmentResult: RecipeAssessmentResult?
    @ControlState private var assessmentResultLoaded = false
    @ControlState private var runtimeResult: RecipeRuntimeReport?
    @ControlState private var runtimeResultLoaded = false
    @ControlState private var runtimeTask: ManagedTask?
    @ControlState private var runtimePlan: RecipeRuntimePlan?
    @ControlState private var runtimeReadAt: Date?
    @ControlState private var runtimeController: NodeConnection?
    @ControlState private var cleanupReview: RuntimeCleanupReview?
    @ControlState private var modelHistory: ModelValidationHistory?
    @ControlState private var modelContext: AssessmentContext?
    @ControlState private var modelReadAt: Date?
    @ControlState private var modelResultLoaded = false
    @ControlState private var modelCleanupReview: ModelCleanupReview?
    @ControlState private var recoveryRequested = false
    @ControlState private var error: String?
    @ControlState private var session: UUID?
    @ControlState private var loading = false
    let timer = Timer.publish(every: 2, on: .main, in: .common).autoconnect()
    var body: some View {
        if ManagedOperation(rawValue: task.action)?.isDownloadOperation == true { ModelDownloadTaskDetailsView(reference: task) }
        else if ManagedOperation(rawValue: task.action)?.isIngressOperation == true { IngressMigrationTaskDetailsView(reference: task) }
        else if task.action == "maintain_power" { MaintenanceTaskDetailsView(reference: task) }
        else { standardBody }
    }
    private var standardBody: some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack { Text("任务进度").font(.title2.bold()); Spacer(); Button("关闭") { dismiss() } }
            Text(task.id).font(.caption.monospaced()).foregroundStyle(.secondary).textSelection(.enabled)
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    ForEach(events) { event in
                        HStack(alignment: .top) {
                            Text(Date(timeIntervalSince1970: event.at).formatted(date: .omitted, time: .standard)).font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                            VStack(alignment: .leading) { Text(taskStatus(event.status)).font(.headline); Text(event.message) }
                        }
                    }
                    if let result { DisclosureGroup("只读诊断详情") { Text(result).font(.system(.caption, design: .monospaced)).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading) } }
                    if let backupResult {
                        GroupBox(backupResult.artifact != nil ? "管理备份已归档" : "离线恢复核验完成") {
                            VStack(alignment: .leading, spacing: 6) {
                                Text(backupResult.backupId).font(.caption.monospaced()).textSelection(.enabled)
                                Text("SHA-256：" + backupResult.sha256).font(.caption.monospaced()).textSelection(.enabled)
                                if let artifact = backupResult.artifact { Text("归档大小：\(artifact.bytes)字节；可在存储与备份页下载。") }
                                if let id = backupResult.restoreId { Text("隔离恢复编号：" + id).font(.caption.monospaced()).textSelection(.enabled) }
                                Text("备份含私有管理配置。离线核验不会恢复模型或业务服务，也不会重跑旧任务。").font(.caption).foregroundStyle(.secondary)
                            }.frame(maxWidth: .infinity, alignment: .leading)
                        }
                    }
                    if let configurationResult { ModeConfigurationResultView(outcome: configurationResult) }
                    if let storageResult {
                        GroupBox("管理归档清理完成") {
                            VStack(alignment: .leading, spacing: 6) {
                                Text(storageResult.backupId).font(.caption.monospaced()).textSelection(.enabled)
                                Text("原归档大小：\(storageResult.removedBytes)字节；历史任务保留。")
                                Text("SHA-256：" + storageResult.sha256).font(.caption.monospaced()).textSelection(.enabled)
                                if storageResult.reconciled { Text("此结果由中断后核对补记，没有再次删除。").font(.caption) }
                                Text("实际可用空间请重新读取存储；未执行设备操作。").font(.caption).foregroundStyle(.secondary)
                            }.frame(maxWidth: .infinity, alignment: .leading)
                        }
                    }
                    if let scheduleResult {
                        GroupBox("预约配置结果") {
                            VStack(alignment: .leading) {
                                Text(scheduleResult.archived ? "预约已归档" : "预约修订\(scheduleResult.revision)已保存")
                                Text(scheduleResult.scheduleId).font(.caption.monospaced()).textSelection(.enabled)
                                Text("配置结果不代表预约操作已执行；请查看发生历史和原任务进度。").font(.caption).foregroundStyle(.secondary)
                            }.frame(maxWidth: .infinity, alignment: .leading)
                        }
                    }
                    if let registryResult { RegistryResultView(outcome: registryResult) }
                    if let alertResult { AlertOperationResultView(outcome: alertResult) }
                    if let weightResult { WeightResultView(result: weightResult) }
                    if let assessmentResult { AssessmentResultView(result: assessmentResult) }
                    if let runtimeResult { RuntimeResultView(result: runtimeResult) }
                    if let modelHistory {
                        ModelTaskResultView(history: modelHistory)
                        if modelHistory.task.status == "needs_attention" {
                            if recoveryRequested { Text("原GPU恢复请求已受理，请按原任务确认清理及入口结果。").foregroundStyle(.secondary) }
                            Button("申请恢复原GPU任务") {
                                guard let modelContext, let modelReadAt else { return }
                                modelCleanupReview = ModelCleanupReview(history: modelHistory, context: modelContext, receivedAt: modelReadAt)
                            }.disabled(recoveryRequested || loading || store.capabilities?.recoverRecipeModel != true || store.capabilities?.role != "admin" || store.pendingSubmission != nil || store.submissionInFlight || store.submissionStorageError != nil)
                        }
                    }
                    if runtimeTask?.status == "needs_attention" {
                        Text("原隔离动作或清理尚未确认，资源锁仍保留。").foregroundStyle(.orange)
                        if recoveryRequested { Text("原恢复请求已受理；请按原任务确认清理结果。结果仍未知时，可关闭后重新核查。").foregroundStyle(.secondary) }
                        Button("申请恢复原隔离清理") {
                            guard let task = runtimeTask, let plan = runtimePlan, let receivedAt = runtimeReadAt, let controller = runtimeController,
                                  let session, let identity = store.capabilities?.identity else { return }
                            cleanupReview = RuntimeCleanupReview(task: task, plan: plan, controller: controller, session: session, identity: identity, receivedAt: receivedAt)
                        }.disabled(recoveryRequested || loading || store.capabilities?.recoverRecipeRuntime != true || store.capabilities?.role != "admin" || store.pendingSubmission != nil || store.submissionInFlight || store.submissionStorageError != nil)
                    }
                }
            }
            if let error { Text(error).foregroundStyle(.orange) }
        }.padding(24).frame(width: 680, height: 520)
        .task { session = store.controlGeneration; await reload() }.onReceive(timer) { _ in Task { await reload() } }
        .sheet(item: $cleanupReview) { review in RuntimeCleanupReviewView(review: review) { recoveryRequested = true }.environmentObject(store) }
        .sheet(item: $modelCleanupReview) { review in ModelCleanupReviewView(review: review) { recoveryRequested = true }.environmentObject(store) }
    }
    func reload() async {
        guard let session, session == store.controlGeneration, !loading else { return }
        loading = true; defer { loading = false }
        do {
            let client = try store.management()
            let items: [TaskEvent] = try await client.call("tasks.events", ["task_id": .string(task.id), "after": .int(0)])
            guard session == store.controlGeneration else { return }
            events = items; error = nil
            if task.action == "cleanup_backup", storageResult == nil, items.last?.status == "succeeded" {
                let current: ManagedTask = try await client.call("tasks.get", ["task_id": .string(task.id)])
                let values: [String: RPCValue] = try await client.call("tasks.result", ["task_id": .string(task.id)])
                guard session == store.controlGeneration else { return }
                guard current.id == task.id, current.actor == task.actor, current.action == task.action, current.idemKey == task.idemKey, current.payload == task.payload else { throw ValidationError("清理原任务身份或参数已变化") }
                storageResult = try StorageCleanupOutcome(task: current, checkpoints: values)
            }
            if ManagedOperation(rawValue: task.action)?.isBackupOperation == true, backupResult == nil, items.last?.status == "succeeded" {
                let current: ManagedTask = try await client.call("tasks.get", ["task_id": .string(task.id)])
                let values: [String: RPCValue] = try await client.call("tasks.result", ["task_id": .string(task.id)])
                guard session == store.controlGeneration else { return }
                guard current.id == task.id, current.actor == task.actor, current.action == task.action, current.idemKey == task.idemKey, current.payload == task.payload else { throw ValidationError("备份原任务身份或参数已变化") }
                backupResult = try BackupTaskOutcome(task: current, checkpoints: values)
            }
            if ManagedOperation(rawValue: task.action)?.isScheduleConfiguration == true, scheduleResult == nil, items.last?.status == "succeeded" {
                let current: ManagedTask = try await client.call("tasks.get", ["task_id": .string(task.id)])
                let values: [String: RPCValue] = try await client.call("tasks.result", ["task_id": .string(task.id)])
                guard session == store.controlGeneration else { return }
                guard current.id == task.id, current.actor == task.actor, current.action == task.action, current.idemKey == task.idemKey, current.payload == task.payload else { throw ValidationError("预约配置原任务身份或参数已变化") }
                scheduleResult = try ScheduleConfigurationOutcome(task: current, checkpoints: values)
            }
            if ManagedOperation(rawValue: task.action)?.isAlertOperation == true, alertResult == nil, items.last?.status == "succeeded" {
                let current: ManagedTask = try await client.call("tasks.get", ["task_id": .string(task.id)])
                let values: [String: RPCValue] = try await client.call("tasks.result", ["task_id": .string(task.id)])
                guard session == store.controlGeneration else { return }
                guard current.id == task.id, current.actor == task.actor, current.action == task.action, current.idemKey == task.idemKey, current.payload == task.payload else { throw ValidationError("告警任务原身份或参数已变化") }
                alertResult = try AlertOperationOutcome(task: current, checkpoints: values)
            }
            if task.action == "registry_save", registryResult == nil, items.last?.status == "succeeded" {
                let current: ManagedTask = try await client.call("tasks.get", ["task_id": .string(task.id)])
                let values: [String: RPCValue] = try await client.call("tasks.result", ["task_id": .string(task.id)])
                guard session == store.controlGeneration else { return }
                guard current.id == task.id, current.actor == task.actor, current.action == task.action, current.idemKey == task.idemKey, current.payload == task.payload else { throw ValidationError("目录任务身份或参数已变化") }
                registryResult = try RegistryConfigurationOutcome(task: current, checkpoints: values)
            }
            if ManagedOperation(rawValue: task.action)?.isModeConfiguration == true, configurationResult == nil, items.last?.status == "succeeded" {
                let current: ManagedTask = try await client.call("tasks.get", ["task_id": .string(task.id)])
                let values: [String: RPCValue] = try await client.call("tasks.result", ["task_id": .string(task.id)])
                guard session == store.controlGeneration else { return }
                guard current.id == task.id, current.actor == task.actor, current.action == task.action, current.idemKey == task.idemKey, current.payload == task.payload else { throw ValidationError("配置任务身份或参数已变化") }
                configurationResult = try ModeConfigurationOutcome(task: current, checkpoints: values)
            }
            if task.action == "verify_recipe_model", !modelResultLoaded {
                guard let identity = store.capabilities?.identity, case let .string(recipeID)? = task.payload["recipe_id"], case let .int(revision)? = task.payload["revision"] else { throw ValidationError("原GPU任务缺少配方或认证身份") }
                let current: ManagedTask = try await client.call("tasks.get", ["task_id": .string(task.id)])
                let values: [String: RPCValue] = try await client.call("tasks.result", ["task_id": .string(task.id)])
                let recipe: ModelRecipe = try await client.call("recipes.get", ["recipe_id": .string(recipeID), "revision": .int(revision)])
                guard session == store.controlGeneration, store.capabilities?.identity == identity else { return }
                guard current.id == task.id, current.action == task.action, current.actor == task.actor, current.idemKey == task.idemKey, current.payload == task.payload else { throw ValidationError("原GPU任务身份或参数变化") }
                modelHistory = try ModelValidationHistory(task: current, checkpoints: values, recipe: recipe)
                modelContext = AssessmentContext(recipe: recipe, controller: client.node, session: session, identity: identity); modelReadAt = Date()
                modelResultLoaded = ["succeeded", "failed", "cancelled"].contains(current.status)
            }
            if task.action == "verify_recipe_runtime", !runtimeResultLoaded {
                let current: ManagedTask = try await client.call("tasks.get", ["task_id": .string(task.id)])
                let value: RecipeRuntimeTaskResult = try await client.call("tasks.result", ["task_id": .string(task.id)])
                guard session == store.controlGeneration else { return }
                guard current.id == task.id, current.action == task.action, current.actor == task.actor, current.idemKey == task.idemKey, current.payload == task.payload else { throw ValidationError("运行时原任务身份或参数变化") }
                runtimeResult = try value.validatedResult(for: current)
                runtimeTask = current; runtimePlan = value.plan; runtimeReadAt = Date(); runtimeController = client.node
                runtimeResultLoaded = ["succeeded", "failed", "cancelled"].contains(current.status)
            }
            if ["succeeded", "failed", "cancelled"].contains(items.last?.status ?? ""), task.action == "assess_recipe", !assessmentResultLoaded {
                let current: ManagedTask = try await client.call("tasks.get", ["task_id": .string(task.id)])
                let value: RecipeAssessmentTaskResult = try await client.call("tasks.result", ["task_id": .string(task.id)])
                guard session == store.controlGeneration else { return }
                guard current.id == task.id, current.action == task.action, current.actor == task.actor, current.idemKey == task.idemKey, current.payload == task.payload else { throw ValidationError("平台任务身份或参数发生变化") }
                if let result = try value.validatedResult(for: current), current.status == "succeeded" { assessmentResult = result }
                else if current.status == "succeeded" { throw ValidationError("任务已完成但缺少平台检查报告") }
                assessmentResultLoaded = true
            }
            if ["succeeded", "failed"].contains(items.last?.status ?? ""), task.action == "verify_model_files", !weightResultLoaded {
                let value: WeightTaskResult = try await client.call("tasks.result", ["task_id": .string(task.id)])
                guard session == store.controlGeneration else { return }
                if let result = try value.validatedResult(for: task) { weightResult = result }
                else if items.last?.status == "succeeded" { throw ValidationError("任务标为成功但缺少完整文件回执") }
                weightResultLoaded = true
            }
            if items.last?.status == "succeeded", task.action == "inspect", result == nil {
                let value: RPCValue = try await client.call("tasks.result", ["task_id": .string(task.id)])
                guard session == store.controlGeneration else { return }
                let encoder = JSONEncoder(); encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
                result = String(data: try encoder.encode(value), encoding: .utf8)
            }
        } catch {
            guard session == store.controlGeneration else { return }
            self.error = error.localizedDescription
        }
    }
}
