import SwiftUI
import Combine
import SparkCore

private typealias PowerState<Value> = SwiftUI.State<Value>

private struct MaintenanceContext {
    let controller: NodeConnection, identity: String, generation: UUID, revision: Int
    @MainActor func matchesIdentity(_ store: AppStore) -> Bool {
        generation == store.controlGeneration && controller == (try? store.management().node) && identity == store.capabilities?.identity && store.capabilities?.role == "admin"
    }
    @MainActor func matches(_ store: AppStore) -> Bool {
        matchesIdentity(store) && revision == store.serviceCatalog?.registryRevision
    }
}

struct MaintenancePowerConsoleView: View {
    @EnvironmentObject var store: AppStore
    @PowerState private var catalog: ServiceCatalog?
    @PowerState private var caps: ControllerCapabilities?
    @PowerState private var context: MaintenanceContext?
    @PowerState private var action = "reboot"
    @PowerState private var selected = Set<String>()
    @PowerState private var plan: MaintenancePlan?
    @PowerState private var reviewedSelection: MaintenanceSelection?
    @PowerState private var receivedAt: Date?
    @PowerState private var receivedUptime: Double?
    @PowerState private var confirmed = false
    @PowerState private var busy = false
    @PowerState private var error: String?
    @PowerState private var notice: String?
    private var nodes: [String] { catalog?.nodes.filter { $0.value.role == "spark" }.keys.sorted() ?? [] }
    private func invalidate() { plan = nil; reviewedSelection = nil; receivedAt = nil; receivedUptime = nil; confirmed = false; error = nil; notice = nil }
    private func fresh(_ plan: MaintenancePlan, at date: Date) -> Bool { guard let receivedUptime else { return false }; return plan.isFresh(at: date) && (0...120).contains(ProcessInfo.processInfo.systemUptime - receivedUptime) }

    var body: some View {
        TimelineView(.periodic(from: Date(), by: 1)) { tick in
            GroupBox("重启与关机") {
                VStack(alignment: .leading, spacing: 12) {
                    Text("先选择电源目标，再核对完整业务影响。单台维护也可能暂停双机服务；协调节点退出后，Mac可能暂时无法读取任务。")
                    if let pending = store.pendingRecoveryDraft {
                        Text("有恢复草案结果待确认，请在任务中心打开原任务：" + pending.taskID).font(.caption).foregroundStyle(.orange).textSelection(.enabled)
                        Button("前往任务中心") { store.page = "任务中心" }
                    }
                    if let storageError = store.recoveryDraftStorageError { Text(storageError).font(.caption).foregroundStyle(.orange) }
                    HStack {
                        Picker("维护动作", selection: $action) { Text("重启").tag("reboot"); Text("关机").tag("poweroff") }.frame(width: 220).disabled(busy).accessibilityIdentifier("maintenance.action")
                        Spacer(); Button("刷新维护能力") { Task { await load() } }.disabled(busy).accessibilityIdentifier("maintenance.refresh")
                    }
                    ForEach(nodes, id: \.self) { node in
                        Toggle((catalog?.nodes[node]?.label ?? node) + "（" + node + "）", isOn: Binding(get: { selected.contains(node) }, set: { if $0 { selected.insert(node) } else { selected.remove(node) }; invalidate() })).disabled(busy || caps?.allowsMaintenancePreview != true).accessibilityIdentifier("maintenance.node." + node)
                    }
                    if caps?.allowsMaintenancePreview != true { Text("当前协调组件尚未提供兼容的管理员维护计划能力。请核对连接、身份及配套组件；目前不能提交电源操作。").foregroundStyle(.secondary) }
                    else if caps?.allowsMaintenanceSubmit != true { Text("维护执行尚未启用或后台未就绪。预检查不形成执行授权，提交保持关闭。").foregroundStyle(.orange) }
                    Button(busy ? "正在核对…" : "生成维护确认计划") { Task { await preview() } }.disabled(busy || selected.isEmpty || caps?.allowsMaintenancePreview != true).accessibilityIdentifier("maintenance.preview")
                    if let plan, context?.matches(store) == true {
                        MaintenancePlanSummary(plan: plan)
                        if !fresh(plan, at: tick.date) { Text("原维护确认窗口已过期，请重新生成计划。").foregroundStyle(.orange) }
                        Toggle("我已核对电源目标、受影响服务及手动恢复要求", isOn: $confirmed).disabled(busy).accessibilityIdentifier("maintenance.confirm")
                        Button(action == "poweroff" ? "确认提交关机计划" : "确认提交重启计划", role: .destructive) { Task { await submit() } }
                            .disabled(busy || !confirmed || !fresh(plan, at: tick.date) || caps?.allowsMaintenanceSubmit != true || store.capabilities?.allowsMaintenanceSubmit != true || store.submissionInFlight || store.pendingSubmission != nil || store.submissionStorageError != nil)
                            .accessibilityIdentifier("maintenance.submit")
                    } else if plan != nil { Text("连接、身份或登记范围已变化，原确认计划已隐藏，请重新核对。").foregroundStyle(.orange) }
                    if busy { ProgressView().controlSize(.small) }
                    if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
                    if let notice { Text(notice).foregroundStyle(.secondary) }
                    Text("已受理任务由协调节点继续处理。取消是申请，须查询原电源回执确认；已停服务不会因取消自动启动。关机后的重新上电需按设备实际能力处理。").font(.caption).foregroundStyle(.secondary)
                }.padding(8).frame(maxWidth: .infinity, alignment: .leading)
            }
        }.task { await load() }.onChange(of: action) { _, _ in invalidate() }
    }
    private func load() async {
        guard !busy else { return }; busy = true; invalidate(); defer { busy = false }
        let session = store.controlGeneration
        do {
            let client = try store.management(), value: ControllerCapabilities = try await client.call("system.capabilities")
            try Task.checkCancellation(); guard session == store.controlGeneration else { return }; caps = value
            let directory: ServiceCatalog = try await client.call("catalog.get")
            try Task.checkCancellation(); guard session == store.controlGeneration, client.node == (try? store.management().node) else { return }
            catalog = directory; selected.formIntersection(nodes)
            if let revision = directory.registryRevision { context = MaintenanceContext(controller: client.node, identity: value.identity, generation: session, revision: revision) } else { context = nil }
        } catch is CancellationError { }
        catch { if session == store.controlGeneration { self.error = "维护能力未读取：" + error.localizedDescription } }
    }
    private func preview() async {
        guard !busy else { return }; busy = true; invalidate(); defer { busy = false }
        do {
            guard let source = context, source.matches(store), caps?.allowsMaintenancePreview == true, let catalog else { throw ValidationError("连接、身份或登记目录仍在刷新，请重新读取") }
            let selection = try MaintenanceSelection(action: action, nodes: selected.sorted(), catalog: catalog)
            let value: MaintenancePlan = try await ManagementClient(node: source.controller).call("maintenance.preview", selection.parameters)
            try Task.checkCancellation(); guard source.matches(store), selection.action == action, Set(selection.nodes) == selected else { return }
            try value.validate(selection: selection, identity: source.identity)
            plan = value; reviewedSelection = selection; receivedAt = Date(); receivedUptime = ProcessInfo.processInfo.systemUptime
        } catch is CancellationError { }
        catch { self.error = "维护计划未生成：" + error.localizedDescription }
    }
    private func submit() async {
        guard !busy, confirmed, let plan, let selection = reviewedSelection, let receivedAt, let source = context, source.matches(store), fresh(plan, at: Date()) else { return }
        busy = true; defer { busy = false }; confirmed = false
        let accepted = await store.submitMaintenance(plan, selection: selection, controller: source.controller, identity: source.identity, generation: source.generation, receivedAt: receivedAt)
        guard source.matches(store) else { return }
        notice = accepted ? "维护原计划已受理，请到任务中心查看阶段和原编号。尚未确认电源或业务结果。" : "本次结果请核对主窗口的原待确认请求；查询或重试会沿用同一编号。"
        self.plan = nil; reviewedSelection = nil
    }
}

private struct MaintenancePlanSummary: View {
    let plan: MaintenancePlan
    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text((plan.action == "reboot" ? "重启" : "关机") + "目标：" + plan.powerNodes.joined(separator: "、")).font(.headline)
            Text("安排顺序：" + plan.powerOrder.joined(separator: " → "))
            Text("受影响设备：" + plan.affectedNodes.joined(separator: "、") + "；业务保护：" + plan.guardNodes.joined(separator: "、"))
            if plan.coordinatorTargeted { Text("目标含管理协调节点，电源安排按协调节点最后处理；连接中断期间请保留原任务。").foregroundStyle(.orange) }
            ForEach(plan.services) { service in
                Text(service.label + "（" + service.id + "） · " + (["running": "运行中", "stopped": "已停止", "loading": "加载中", "unknown": "未知"][service.state] ?? "未知") + (service.isProtected ? " · 受保护服务" : "") + (service.managedStop ? "" : " · 停止能力未就绪")).font(.caption)
            }
            Text("按依赖停止：" + plan.stopOrder.joined(separator: " → ")).font(.caption)
            Text("恢复策略：手动。只覆盖已登记对象；未登记进程和外部业务需另外核对。维护不会自动解除Dify应用归档。").font(.caption).foregroundStyle(.secondary)
            Text("目录修订\(plan.registryRevision) · 确认截止 " + Date(timeIntervalSince1970: plan.expiresAt).formatted(date: .omitted, time: .standard)).font(.caption)
            Text("计划：" + plan.previewID + " · " + plan.sha256).font(.caption.monospaced()).textSelection(.enabled).lineLimit(2)
        }.padding(10).frame(maxWidth: .infinity, alignment: .leading).background(.background, in: RoundedRectangle(cornerRadius: 8))
    }
}

struct MaintenanceTaskDetailsView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let reference: ManagedTask
    @PowerState private var source: MaintenanceContext?
    @PowerState private var plan: MaintenancePlan?
    @PowerState private var latest: ManagedTask?
    @PowerState private var events: [TaskEvent] = []
    @PowerState private var recoveryPreflight: MaintenanceRecoveryPreflight?
    @PowerState private var recoveryUptime: Double?
    @PowerState private var recoveryModes: MaintenanceRecoveryModes?
    @PowerState private var recoveryModesUptime: Double?
    @PowerState private var recoveryModesSupported = false
    @PowerState private var recoveryHistorySupported = false
    @PowerState private var recoveryPlanSupported = false
    @PowerState private var recoveryReadinessSupported = false
    @PowerState private var recoveryReadiness: MaintenanceRecoveryReadiness?
    @PowerState private var recoveryHistory: MaintenanceRecoveryDraftHistory?
    @PowerState private var recoveryCandidate: MaintenanceRecoveryCandidate?
    @PowerState private var recoveryCandidateUptime: Double?
    @PowerState private var recoveryCandidateDraftID: String?
    @PowerState private var selectedRecoveryMode: String?
    @PowerState private var recoverySupported = false
    @PowerState private var recoveryVersion = 1
    @PowerState private var busy = false
    @PowerState private var error: String?
    @PowerState private var confirmingCancel = false
    @PowerState private var confirmingWithdrawDraft = false
    @PowerState private var confirmedWithdrawRequest: RecoveryDraftRequest?
    @PowerState private var completionPreview: MaintenanceCompletionPreview?
    @PowerState private var completionPreviewUptime: Double?
    @PowerState private var completionReplacement: MaintenanceCompletionRequest?
    @PowerState private var completionReplacementID: String?
    @PowerState private var completionConfirmed = false
    @PowerState private var completionIntents: [String: [String: RPCValue]] = [:]
    @PowerState private var completionPreviewSupported = false
    @PowerState private var confirmingCompletionWithdrawal = false
    @PowerState private var completionWithdrawalRequest: MaintenanceCompletionRequest?
    private let timer = Timer.publish(every: 3, on: .main, in: .common).autoconnect()
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack { Text("原维护任务").font(.title2.bold()); Spacer(); Button("关闭") { dismiss() } }
            Text(reference.id).font(.caption.monospaced()).textSelection(.enabled)
            ScrollView {
                VStack(alignment: .leading, spacing: 10) {
                    if let source, source.matchesIdentity(store), let plan, let latest {
                        Text("当前阶段：" + taskStatus(latest.status)).font(.headline)
                        if plan.registryRevision != store.serviceCatalog?.registryRevision { Text("当前登记目录已更新；此处保留原计划修订\(plan.registryRevision)供查询与申请取消，不据此提交新维护。").font(.caption).foregroundStyle(.orange) }
                        MaintenancePlanSummary(plan: plan)
                        ForEach(events) { event in Text(Date(timeIntervalSince1970: event.at).formatted(date: .omitted, time: .standard) + " · " + event.message).font(.caption).textSelection(.enabled) }
                        Text("重启观察、电源回执、服务恢复和业务验证分别核对。待核查会保留影响锁；断线不能确认关机。当前页面不执行服务恢复。").font(.caption).foregroundStyle(.secondary)
                        if latest.status == "needs_attention" || store.pendingCompletion?.taskID == latest.id || store.completionStorageError != nil {
                            GroupBox("原电源联锁收尾") {
                                VStack(alignment: .leading, spacing: 8) {
                                    Text("仅核对已发送电源安排和新的启动身份。收尾不启动服务，也不代表业务恢复。 ").font(.caption)
                                    if let pending = store.pendingCompletion, pending.taskID == latest.id {
                                        Text("原请求：" + pending.key + " · 节点 " + pending.nodeID).font(.caption.monospaced()).textSelection(.enabled)
                                        HStack {
                                            Button("查询原请求") { Task { await store.resolveCompletion(pending) } }
                                            Button("按原编号重试") { Task { await store.resolveCompletion(pending, allowSubmit: true) } }
                                            Button("核对原回执") { Task { await store.resolveCompletion(pending, reconcile: true) } }.disabled(store.completionReceipt?.state != "sending")
                                            Button("撤回未受理请求") { completionWithdrawalRequest = pending; confirmingCompletionWithdrawal = true }.disabled(store.capabilities?.maintenanceCompletionWithdraw != true)
                                        }.disabled(busy || store.completionInFlight)
                                    } else if store.pendingCompletion != nil {
                                        Text("另有原收尾请求待确认，请先打开其原维护任务。 ").font(.caption).foregroundStyle(.orange)
                                    }
                                    if let storageError = store.completionStorageError {
                                        Text(storageError).font(.caption).foregroundStyle(.orange)
                                        Button("重新读取本机收尾记录") { store.reloadCompletion() }.disabled(store.completionInFlight)
                                    }
                                    if let notice = store.completionNotice, store.completionNoticeTask == latest.id, let noticeNode = store.completionNoticeNode, plan.powerNodes.contains(noticeNode), let noticeIdentity = store.completionNoticeIdentity, noticeIdentity.utf8.elementsEqual(source.identity.utf8), let noticeController = store.completionNoticeController, sameController(noticeController, source.controller) { Text(noticeNode + " · " + notice).font(.caption).foregroundStyle(.orange).textSelection(.enabled) }
                                    ForEach(plan.powerNodes.filter { latest.status == "needs_attention" && completionIntents[$0] != nil }, id: \.self) { node in
                                        Button("核对 " + node + " 的原电源收尾") { Task { await inspectCompletion(node) } }
                                            .disabled(busy || store.completionInFlight || !completionPreviewSupported || store.completionStorageError != nil || (store.pendingCompletion != nil && (store.pendingCompletion?.taskID != latest.id || store.pendingCompletion?.nodeID != node || store.completionReceipt?.state != "accepted" || Date().timeIntervalSince1970 <= (store.pendingCompletion?.previewExpiresAt ?? .infinity))))
                                            .accessibilityIdentifier("maintenance.completion.preview." + node)
                                    }
                                    if let candidate = completionPreview, let uptime = completionPreviewUptime {
                                        VStack(alignment: .leading, spacing: 5) {
                                            Text("节点 " + candidate.nodeID + " · 原动作 " + candidate.originalActionID).font(.caption.monospaced()).textSelection(.enabled)
                                            Text("当前启动身份：" + candidate.recoveryBoot + "；截止 " + Date(timeIntervalSince1970: candidate.expiresAt).formatted(date: .omitted, time: .standard)).font(.caption)
                                            let fresh = candidate.isFresh(at: Date()) && (0...30).contains(ProcessInfo.processInfo.systemUptime - uptime)
                                            if !fresh { Text("观察已过期，请重新核对。 ").font(.caption).foregroundStyle(.orange) }
                                            Toggle("我已核对原节点、启动身份和服务恢复边界", isOn: $completionConfirmed).disabled(busy || store.completionInFlight || !fresh)
                                            Button(completionReplacement == nil ? "确认原电源收尾" : "确认替换过期的未领取请求", role: .destructive) {
                                                guard store.pendingCompletion == completionReplacement, completionReplacement == nil || (store.completionReceipt?.state == "accepted" && store.completionReceipt?.requestID == completionReplacementID) else { completionPreview = nil; completionConfirmed = false; return }
                                                completionConfirmed = false
                                                let old = completionReplacement
                                                Task { await store.prepareCompletion(candidate, controller: source.controller, identity: source.identity, generation: source.generation, receivedUptime: uptime, replacing: old); completionPreview = nil; completionPreviewUptime = nil }
                                            }.disabled(busy || store.completionInFlight || !fresh || !completionConfirmed || store.pendingCompletion != completionReplacement || (completionReplacement != nil && (store.completionReceipt?.state != "accepted" || store.completionReceipt?.requestID != completionReplacementID)) || (completionReplacement == nil ? store.capabilities?.maintenanceCompletionAccept != true : store.capabilities?.maintenanceCompletionReplace != true))
                                                .accessibilityIdentifier("maintenance.completion.confirm")
                                        }.padding(8).background(.background, in: RoundedRectangle(cornerRadius: 6))
                                    }
                                }.frame(maxWidth: .infinity, alignment: .leading)
                            }
                        }
                        if let pending = store.pendingRecoveryDraft, pending.taskID == latest.id {
                            VStack(alignment: .leading, spacing: 5) {
                                Text("恢复草案结果待确认 · 请求编号 " + pending.key).font(.caption).textSelection(.enabled)
                                HStack {
                                    Button("查询原草案") { Task { await store.resolveRecoveryDraft(plan: plan, request: pending, allowSubmit: false) } }
                                    Button("按原编号重试") { Task { await store.resolveRecoveryDraft(plan: plan, request: pending, allowSubmit: true) } }
                                    Button("封存原请求") { confirmedWithdrawRequest = pending; confirmingWithdrawDraft = true }.disabled(store.capabilities?.maintenanceRecoveryDraftWithdraw != true)
                                }.disabled(busy || store.recoveryDraftInFlight)
                            }.foregroundStyle(.orange)
                        }
                        if let notice = store.recoveryDraftNotice, let noticeController = store.recoveryDraftNoticeController, store.recoveryDraftNoticeTask == latest.id, store.recoveryDraftNoticeIdentity == source.identity, sameController(noticeController, source.controller) { Text(notice).font(.caption).textSelection(.enabled) }
                        if ["needs_attention", "cancelled"].contains(latest.status) {
                            Button("查看已保存恢复草案") { Task { await inspectRecoveryHistory() } }.disabled(busy || !recoveryHistorySupported).accessibilityIdentifier("maintenance.recovery-history")
                            if let recoveryHistory {
                                VStack(alignment: .leading, spacing: 6) {
                                    if recoveryHistory.drafts.isEmpty { Text("当前身份没有保存的恢复草案。 ").font(.caption) }
                                    ForEach(recoveryHistory.drafts) { draft in
                                        HStack {
                                            Text((draft.modeName ?? "人工恢复") + " · " + Date(timeIntervalSince1970: draft.createdAt).formatted(date: .abbreviated, time: .standard)).font(.caption)
                                            Text(draft.id).font(.caption.monospaced()).textSelection(.enabled)
                                            Spacer()
                                            Button("核对候选步骤") { Task { await inspectRecoveryCandidate(draft) } }
                                                .disabled(busy || !recoveryPlanSupported || draft.policy != "approved_mode" || draft.requestKey == nil)
                                                .accessibilityIdentifier("maintenance.recovery-plan." + draft.id)
                                        }
                                    }
                                    Text("草案历史不代表批准仍有效；人工草案和旧编号草案仅供查询。 ").font(.caption).foregroundStyle(.secondary)
                                }
                            }
                            if let candidate = recoveryCandidate, let draftID = recoveryCandidateDraftID {
                                TimelineView(.periodic(from: .now, by: 1)) { tick in
                                    let fresh = candidate.isFresh(at: tick.date) && (recoveryReadiness?.isFresh(at: tick.date) ?? true) && recoveryCandidateUptime.map { (0...30).contains(ProcessInfo.processInfo.systemUptime - $0) } == true
                                    VStack(alignment: .leading, spacing: 5) {
                                        Text(fresh ? "恢复候选步骤 · 本次核对" : "恢复候选步骤 · 已过期，请重新核对").font(.headline).foregroundStyle(fresh ? Color.primary : Color.orange)
                                        Text("草案 " + draftID).font(.caption.monospaced()).textSelection(.enabled)
                                        if candidate.steps.isEmpty { Text("当前候选没有列出操作步骤，请继续核对以下阻断和范围。 ").font(.caption) }
                                        ForEach(candidate.steps) { step in Text((step.action == "start" ? "启动 " : "停止 ") + step.service + " · " + step.node).font(.caption) }
                                        if !candidate.additionalLocks.isEmpty { Text("需要额外锁：" + candidate.additionalLocks.joined(separator: "、")).font(.caption).foregroundStyle(.orange) }
                                        if !candidate.unspecifiedServices.isEmpty { Text("未指定的受影响服务：" + candidate.unspecifiedServices.joined(separator: "、")).font(.caption).foregroundStyle(.orange) }
                                        if !candidate.additionalServices.isEmpty { Text("模式额外服务：" + candidate.additionalServices.joined(separator: "、")).font(.caption) }
                                        if !candidate.additionalNodes.isEmpty { Text("模式额外设备：" + candidate.additionalNodes.joined(separator: "、")).font(.caption) }
                                        if !candidate.outsideImpactServices.isEmpty { Text("影响范围外需重查：" + candidate.outsideImpactServices.joined(separator: "、")).font(.caption).foregroundStyle(.orange) }
                                        ForEach(candidate.blockers, id: \.self) { blocker in Text(recoveryBlockerLabel(blocker)).font(.caption).foregroundStyle(.orange) }
                                        if let readiness = recoveryReadiness {
                                            Text("现场入口与队列核对").font(.caption.weight(.semibold))
                                            if readiness.runtimeBlockers.isEmpty { Text("本次已覆盖的现场检查未发现阻碍。 ").font(.caption) }
                                            ForEach(readiness.runtimeBlockers, id: \.self) { blocker in Text(recoveryBlockerLabel(blocker)).font(.caption).foregroundStyle(.orange) }
                                        }
                                        Text("候选仅供核对，尚未受理恢复，也没有启动服务、开放入口或完成业务验证。 ").font(.caption).foregroundStyle(.secondary)
                                    }.padding(8).frame(maxWidth: .infinity, alignment: .leading).background(.background, in: RoundedRectangle(cornerRadius: 8))
                                }
                            }
                            Button("核对服务恢复影响") { Task { await inspectRecovery() } }.disabled(busy || !recoverySupported).accessibilityIdentifier("maintenance.recovery-preflight")
                            if !recoverySupported { Text("当前协调组件未提供恢复影响预检查。服务恢复尚未接通。 ").font(.caption).foregroundStyle(.secondary) }
                            Button("查看已批准恢复模式") { Task { await inspectRecoveryModes() } }.disabled(busy || !recoveryModesSupported).accessibilityIdentifier("maintenance.recovery-modes")
                            if !recoveryModesSupported { Text("当前协调组件未提供已批准模式候选；可继续核对原维护影响。 ").font(.caption).foregroundStyle(.secondary) }
                            if let recoveryModes {
                                TimelineView(.periodic(from: .now, by: 1)) { _ in
                                    let fresh = recoveryModesUptime.map { (0...30).contains(ProcessInfo.processInfo.systemUptime - $0) } == true
                                    VStack(alignment: .leading, spacing: 6) {
                                        Text(fresh ? "已批准模式 · 本次读取" : "已批准模式 · 结果已过期，请重新读取").font(.headline).foregroundStyle(fresh ? Color.primary : Color.orange)
                                        Text("模式与批准可能随时变化；此处仅供查看，恢复前须重新检查。").font(.caption).foregroundStyle(.secondary)
                                        if recoveryModes.modes.isEmpty { Text("当前没有符合原登记目录的已批准模式。可在模式管理中查看或单独批准。").font(.caption) }
                                        ForEach(recoveryModes.modes) { candidate in
                                            Button((selectedRecoveryMode == candidate.id ? "✓ " : "") + candidate.mode.name + " · 修订 " + String(candidate.mode.revision)) { selectedRecoveryMode = candidate.id }.disabled(!fresh)
                                                .accessibilityIdentifier("maintenance.recovery-mode." + candidate.id)
                                        }
                                        if fresh, let selected = recoveryModes.modes.first(where: { $0.id == selectedRecoveryMode }) {
                                            VStack(alignment: .leading, spacing: 4) {
                                                Text("批准人：" + selected.approvedBy + " · 目录修订 " + String(selected.mode.catalogRevision ?? 0)).font(.caption)
                                                Text("设备范围：" + selected.mode.scope.joined(separator: "、")).font(.caption)
                                                ForEach(selected.mode.desired.keys.sorted(), id: \.self) { id in Text(id + " · " + (selected.mode.desired[id] == "running" ? "运行" : "停止")).font(.caption) }
                                                if !selected.unspecifiedServices.isEmpty { Text("未指定受影响服务：" + selected.unspecifiedServices.joined(separator: "、")).font(.caption).foregroundStyle(.orange) }
                                                if !selected.additionalServices.isEmpty { Text("模式中额外服务：" + selected.additionalServices.joined(separator: "、")).font(.caption).foregroundStyle(.orange) }
                                                if !selected.additionalNodes.isEmpty { Text("模式中额外设备：" + selected.additionalNodes.joined(separator: "、")).font(.caption).foregroundStyle(.orange) }
                                                Button("保存所选模式草案") {
                                                    let choice: [String: RPCValue] = ["policy": .string("approved_mode"), "mode_id": .string(selected.mode.id), "revision": .int(selected.mode.revision), "approval_id": .string(selected.approvalID), "mode_sha256": .string(selected.modeSHA)]
                                                    Task { await store.prepareRecoveryDraft(plan: plan, taskID: latest.id, choice: choice, controller: source.controller, identity: source.identity, generation: source.generation) }
                                                }.disabled(busy || store.recoveryDraftInFlight || store.pendingRecoveryDraft != nil || store.recoveryDraftStorageError != nil || store.capabilities?.maintenanceRecoveryDrafts != true || store.capabilities?.maintenanceRecoveryDraftProtocol != 3)
                                            }.padding(8).frame(maxWidth: .infinity, alignment: .leading).background(.background, in: RoundedRectangle(cornerRadius: 8))
                                        }
                                        Text("当前仅查看候选，不会提交恢复或启动服务。").font(.caption).foregroundStyle(.secondary)
                                    }
                                }
                            }
                            if let recoveryPreflight {
                                TimelineView(.periodic(from: .now, by: 1)) { tick in
                                    let fresh = recoveryPreflight.isFresh(at: tick.date) && recoveryUptime.map { (0...30).contains(ProcessInfo.processInfo.systemUptime - $0) } == true
                                    VStack(alignment: .leading, spacing: 4) {
                                        Text(fresh ? "恢复影响 · 已核对" : "恢复影响 · 采样已过期，请重新核对").font(.headline).foregroundStyle(fresh ? Color.primary : Color.orange)
                                        Text(recoveryPreflight.lockMode == "parent" ? "原维护仍持影响锁。" : "原任务已取消，恢复前须重新取得影响锁。")
                                        if !recoveryPreflight.conflicts.isEmpty { Text("资源已占用：" + recoveryPreflight.conflicts.joined(separator: "、")).foregroundStyle(.orange) }
                                        ForEach(recoveryPreflight.nodes) { node in Text(node.id + " · " + (["fresh": "采样新鲜", "stale": "采样过期", "unknown": "状态未知"][node.status(at: tick.date)] ?? "状态未知") + " · 启动：" + (node.boot ?? "未知")).font(.caption.monospaced()).textSelection(.enabled) }
                                        if let interlocks = recoveryPreflight.interlocks {
                                            ForEach(interlocks) { item in
                                                let label = ["no_intent": "无原电源意图", "pending_power": "原电源安排仍待处理", "closed": "原电源安排已拒绝或已取消", "completion_required": "等待电源联锁收尾", "released": "电源联锁已收尾", "unknown": "电源联锁未知"][item.state] ?? "电源联锁未知"
                                                Text(item.id + " · " + (fresh ? label : "上次核对：" + label + "（已过期）")).font(.caption).textSelection(.enabled)
                                            }
                                        } else { Text("当前未取得电源联锁核对，状态未知。").font(.caption).foregroundStyle(.secondary) }
                                        Text("恢复执行尚未接通；此检查没有启动服务或开放入口。").font(.caption).foregroundStyle(.secondary)
                                        Button("保存人工恢复草案") {
                                            Task { await store.prepareRecoveryDraft(plan: plan, taskID: latest.id, choice: ["policy": .string("manual")], controller: source.controller, identity: source.identity, generation: source.generation) }
                                        }.disabled(!fresh || busy || store.recoveryDraftInFlight || store.pendingRecoveryDraft != nil || store.recoveryDraftStorageError != nil || store.capabilities?.maintenanceRecoveryDrafts != true || store.capabilities?.maintenanceRecoveryDraftProtocol != 3)
                                    }
                                }
                            }
                        }
                        Button("申请取消原电源安排", role: .destructive) { confirmingCancel = true }.disabled(busy || !latest.canRequestCancel).accessibilityIdentifier("maintenance.cancel")
                    } else { Text("尚未取得当前身份下的原维护记录，或连接与登记范围已变化。").foregroundStyle(.secondary) }
                    if let error { Text(error).foregroundStyle(.orange) }
                }.frame(maxWidth: .infinity, alignment: .leading)
            }
            HStack { Button("刷新原任务") { Task { await load() } }.disabled(busy); if busy { ProgressView().controlSize(.small) } }
        }.padding(24).frame(width: 760, height: 650).task { await load() }.onReceive(timer) { _ in Task { await load() } }
            .onChange(of: store.pendingCompletion) { _, _ in completionPreview = nil; completionPreviewUptime = nil; completionConfirmed = false }
            .onChange(of: store.completionReceipt?.state) { _, _ in completionPreview = nil; completionPreviewUptime = nil; completionConfirmed = false }
            .confirmationDialog("撤回原收尾请求？", isPresented: $confirmingCompletionWithdrawal, titleVisibility: .visible) {
                Button("撤回未受理请求", role: .destructive) {
                    if let pending = completionWithdrawalRequest, store.pendingCompletion == pending, pending.taskID == reference.id { Task { await store.withdrawCompletion(pending) } }
                }
                Button("返回", role: .cancel) { }
            } message: { Text("未受理时将封存原编号，防止迟到确认；若已受理，则保留原请求并继续查询，不会取消已安排的节点动作。") }
            .confirmationDialog("申请取消原电源安排？", isPresented: $confirmingCancel, titleVisibility: .visible) {
                Button("申请取消", role: .destructive) { Task { await cancel() } }; Button("返回", role: .cancel) { }
            } message: { Text("安排可能已进入发送阶段，取消不保证及时阻止重启或关机。应用将查询原动作；已停服务不会自动恢复。") }
            .confirmationDialog("封存原草案请求？", isPresented: $confirmingWithdrawDraft, titleVisibility: .visible) {
                Button("封存原请求", role: .destructive) {
                    if let plan, let pending = confirmedWithdrawRequest, store.pendingRecoveryDraft == pending, pending.taskID == reference.id, plan.sha256 == pending.originalPlanSHA { Task { await store.withdrawRecoveryDraft(plan: plan, request: pending) } }
                }
                Button("返回", role: .cancel) { }
            } message: { Text("如果草案已经保存，会显示原草案；否则封存原编号，阻止迟到请求保存。不会执行服务恢复。") }
    }
    private func load() async {
        guard !busy else { return }; busy = true; defer { busy = false }; let session = store.controlGeneration
        do {
            let client = try store.management(), caps: ControllerCapabilities = try await client.call("system.capabilities")
            guard session == store.controlGeneration, caps.role == "admin", caps.maintenanceTasks == true else { throw ValidationError("当前身份或组件不能读取维护记录") }
            let task: ManagedTask = try await client.call("tasks.get", ["task_id": .string(reference.id)])
            let records: [String: RPCValue] = try await client.call("tasks.result", ["task_id": .string(reference.id)])
            guard case let .object(raw)? = records["maintenance-plan"] else { throw ValidationError("原维护任务缺少持久计划") }
            let original = try MaintenancePlan(raw: raw), history: [TaskEvent] = try await client.call("tasks.events", ["task_id": .string(reference.id)])
            var intents: [String: [String: RPCValue]] = [:]
            for (key, value) in records where key.hasPrefix("maintenance-intent:") {
                let node = String(key.dropFirst("maintenance-intent:".count))
                guard original.powerNodes.contains(node), case let .object(intent) = value else { throw ValidationError("原电源意图范围或格式无效") }
                intents[node] = intent
            }
            try Task.checkCancellation()
            guard task.id == reference.id, task.actor == reference.actor, task.action == "maintain_power", task.idemKey == reference.idemKey, task.payload == reference.payload, task.payload == original.payload, task.actor == original.actor, caps.identity == reference.actor else { throw ValidationError("维护回执不是原身份和原请求") }
            let context = MaintenanceContext(controller: client.node, identity: caps.identity, generation: session, revision: original.registryRevision)
            guard context.matchesIdentity(store) else { throw ValidationError("原维护连接或认证身份已变化") }
            if completionIntents != intents || latest?.status != task.status || plan?.sha256 != original.sha256 || source?.matchesIdentity(store) != true { completionPreview = nil; completionPreviewUptime = nil; completionConfirmed = false }
            completionIntents = intents; completionPreviewSupported = caps.maintenanceCompletionPreviews == true
            if latest?.status != task.status || plan?.sha256 != original.sha256 || source?.matchesIdentity(store) != true { recoveryPreflight = nil; recoveryUptime = nil; recoveryModes = nil; recoveryModesUptime = nil; selectedRecoveryMode = nil; recoveryHistory = nil; recoveryCandidate = nil; recoveryReadiness = nil; recoveryCandidateUptime = nil; recoveryCandidateDraftID = nil }
            recoveryModesSupported = caps.maintenanceRecoveryModes == true
            recoveryHistorySupported = caps.maintenanceRecoveryDraftHistory == true
            recoveryPlanSupported = caps.maintenanceRecoveryPlans == true
            let readinessSupported = caps.maintenanceRecoveryReadiness == true
            if recoveryReadinessSupported != readinessSupported { recoveryCandidate = nil; recoveryReadiness = nil; recoveryCandidateUptime = nil; recoveryCandidateDraftID = nil }
            recoveryReadinessSupported = readinessSupported
            if !recoveryHistorySupported { recoveryHistory = nil; recoveryCandidate = nil; recoveryReadiness = nil; recoveryCandidateUptime = nil; recoveryCandidateDraftID = nil }
            if !recoveryPlanSupported { recoveryCandidate = nil; recoveryReadiness = nil; recoveryCandidateUptime = nil; recoveryCandidateDraftID = nil }
            if !recoveryModesSupported { recoveryModes = nil; recoveryModesUptime = nil; selectedRecoveryMode = nil }
            recoverySupported = caps.maintenanceRecoveryPreflight == true && (caps.maintenanceRecoveryPreflightVersions == nil || caps.maintenanceRecoveryPreflightVersions?.contains(1) == true || caps.maintenanceRecoveryPreflightVersions?.contains(2) == true)
            recoveryVersion = caps.maintenanceRecoveryPreflightVersions?.contains(2) == true ? 2 : 1
            source = context; plan = original; latest = task; events = history; error = nil
        } catch is CancellationError { }
        catch { if session == store.controlGeneration { self.error = "原维护读取未完成：" + error.localizedDescription } }
    }
    private func recoveryBlockerLabel(_ blocker: String) -> String {
        let fixed = ["resource_conflict": "原影响资源被其他任务占用", "parent_locks_reacquire_required": "需要重新取得原维护影响锁", "additional_locks_required": "需要取得额外资源锁", "affected_services_unspecified": "部分受影响服务未指定恢复目标", "outside_impact_recheck_required": "原影响范围外的依赖需重新核对"]
        if let label = fixed[blocker] { return label }
        let parts = blocker.split(separator: ":", maxSplits: 1).map(String.init)
        guard parts.count == 2 else { return blocker }
        let names = ["pending_power": "原电源安排仍待处理", "completion_required": "电源联锁等待收尾", "unknown": "电源联锁未知", "entry_open": "入口仍开放", "entry_unknown": "入口状态未知", "route_unknown": "路由状态未知", "route_production": "路由仍指向生产", "business_unknown": "业务活动未知", "business_active": "业务仍有活动", "service_unknown": "服务状态未知", "queue_unknown": "队列状态未知", "queue_active": "队列仍有请求", "queue_unverified": "队列口径待核实", "registered_service_unknown": "登记服务状态未知"]
        return parts[1] + " · " + (names[parts[0]] ?? "状态未知")
    }
    private func inspectCompletion(_ node: String) async {
        guard !busy, completionPreviewSupported, let source, source.matchesIdentity(store), let plan, let latest, latest.status == "needs_attention", completionIntents[node] != nil else { return }
        busy = true; completionPreview = nil; completionPreviewUptime = nil; completionConfirmed = false; error = nil; defer { busy = false }
        let started = ProcessInfo.processInfo.systemUptime, originalIntents = completionIntents, old = store.pendingCompletion, oldID = store.completionReceipt?.requestID, oldState = store.completionReceipt?.state
        do {
            let client = ManagementClient(node: source.controller)
            let raw: [String: RPCValue] = try await client.call("maintenance.completion.preview", ["task_id": .string(latest.id), "node_id": .string(node), "expected_actor": .string(source.identity)])
            let records: [String: RPCValue] = try await client.call("tasks.result", ["task_id": .string(latest.id)])
            var current: [String: [String: RPCValue]] = [:]
            for (key, value) in records where key.hasPrefix("maintenance-intent:") {
                let id = String(key.dropFirst("maintenance-intent:".count))
                guard plan.powerNodes.contains(id), case let .object(intent) = value else { throw ValidationError("原电源意图范围或格式已变化") }
                current[id] = intent
            }
            try Task.checkCancellation()
            guard source.matchesIdentity(store), self.latest?.id == latest.id, self.latest?.status == latest.status, self.plan?.sha256 == plan.sha256, current == originalIntents, current == completionIntents, old == store.pendingCompletion, oldID == store.completionReceipt?.requestID, oldState == store.completionReceipt?.state, (0...30).contains(ProcessInfo.processInfo.systemUptime - started) else { throw ValidationError("原维护任务、连接或电源意图在核对期间已变化") }
            let candidate = try MaintenanceCompletionPreview(raw: raw, original: plan, taskID: latest.id, identity: source.identity, nodeID: node, originalIntents: current)
            guard candidate.isFresh(at: Date()) else { throw ValidationError("原收尾候选已过期") }
            completionPreview = candidate; completionPreviewUptime = started; completionReplacement = old; completionReplacementID = oldID
        } catch is CancellationError { }
        catch { if source.matchesIdentity(store) { self.error = "原电源收尾未能核对：" + error.localizedDescription } }
    }
    private func inspectRecoveryHistory() async {
        guard !busy, recoveryHistorySupported, let source, source.matchesIdentity(store), let plan, let latest else { return }
        busy = true; recoveryHistory = nil; recoveryCandidate = nil; recoveryReadiness = nil; recoveryCandidateUptime = nil; recoveryCandidateDraftID = nil; error = nil; defer { busy = false }
        do {
            let raw: [String: RPCValue] = try await ManagementClient(node: source.controller).call("maintenance.recovery.drafts", ["task_id": .string(latest.id)])
            try Task.checkCancellation()
            guard source.matchesIdentity(store), self.latest?.id == latest.id, self.latest?.status == latest.status, self.plan?.sha256 == plan.sha256, recoveryHistorySupported else { return }
            recoveryHistory = try MaintenanceRecoveryDraftHistory(raw: raw, original: plan, taskID: latest.id)
        } catch is CancellationError { }
        catch { if source.matchesIdentity(store) { self.error = "恢复草案历史未读取：" + error.localizedDescription } }
    }
    private func inspectRecoveryCandidate(_ saved: MaintenanceRecoveryDraftHistory.Draft) async {
        guard !busy, recoveryPlanSupported, saved.policy == "approved_mode", let key = saved.requestKey, let source, source.matchesIdentity(store), let plan, let latest else { return }
        busy = true; recoveryCandidate = nil; recoveryReadiness = nil; recoveryCandidateUptime = nil; recoveryCandidateDraftID = nil; error = nil; defer { busy = false }; let started = ProcessInfo.processInfo.systemUptime
        do {
            let client = ManagementClient(node: source.controller)
            let draft: [String: RPCValue] = try await client.call("maintenance.recovery.draft.get", ["task_id": .string(latest.id), "draft_id": .string(saved.id)])
            guard case let .object(choice)? = draft["choice"], case let .object(mode)? = draft["mode"], mode["name"] == saved.modeName.map(RPCValue.string) else { throw ValidationError("原草案内容与历史摘要不一致") }
            let request = try RecoveryDraftRequest(taskID: latest.id, originalPlanSHA: plan.sha256, identity: source.identity, controller: source.controller, choice: choice, key: key)
            let receipt = try MaintenanceRecoveryDraftReceipt(raw: draft, original: plan, request: request)
            guard receipt.draftID == saved.id, receipt.createdAt == saved.createdAt, receipt.expiresAt == saved.expiresAt else { throw ValidationError("原草案编号或时间与历史摘要不一致") }
            let hasReadiness = recoveryReadinessSupported
            let raw: [String: RPCValue] = try await client.call(hasReadiness ? "maintenance.recovery.readiness" : "maintenance.recovery.plan", ["task_id": .string(latest.id), "draft_id": .string(saved.id)])
            try Task.checkCancellation()
            guard source.matchesIdentity(store), self.latest?.id == latest.id, self.latest?.status == latest.status, self.plan?.sha256 == plan.sha256, recoveryPlanSupported, recoveryReadinessSupported == hasReadiness else { return }
            let readiness = try hasReadiness ? MaintenanceRecoveryReadiness(raw: raw, original: plan, request: request, draft: draft) : nil
            let candidate = try readiness?.candidate ?? MaintenanceRecoveryCandidate(raw: raw, original: plan, request: request, draft: draft)
            guard candidate.isFresh(at: Date()), readiness?.isFresh(at: Date()) ?? true, (0...(hasReadiness ? 90 : 30)).contains(ProcessInfo.processInfo.systemUptime - started) else { throw ValidationError("恢复候选采样已过期，请重新核对") }
            recoveryCandidate = candidate; recoveryReadiness = readiness; recoveryCandidateUptime = ProcessInfo.processInfo.systemUptime; recoveryCandidateDraftID = saved.id
        } catch is CancellationError { }
        catch { if source.matchesIdentity(store) { self.error = "恢复候选未核对：" + error.localizedDescription } }
    }
    private func inspectRecovery() async {
        guard !busy, recoverySupported, let source, source.matchesIdentity(store), let plan, let latest, ["needs_attention", "cancelled"].contains(latest.status) else { return }
        busy = true; recoveryPreflight = nil; recoveryUptime = nil; error = nil; defer { busy = false }; let version = recoveryVersion
        do {
            var parameters: [String: RPCValue] = ["task_id": .string(latest.id)]; if version == 2 { parameters["version"] = .int(2) }
            let raw: [String: RPCValue] = try await ManagementClient(node: source.controller).call("maintenance.recovery.preflight", parameters)
            try Task.checkCancellation(); guard source.matchesIdentity(store), self.latest?.id == latest.id, self.latest?.status == latest.status, self.plan?.sha256 == plan.sha256, recoveryVersion == version else { return }
            guard raw["schema_version"] == .int(version) else { throw ValidationError("恢复预检查返回版本与协商版本不一致") }
            let result = try MaintenanceRecoveryPreflight(raw: raw, original: plan, taskID: latest.id)
            guard result.isFresh(at: Date()) else { throw ValidationError("恢复影响采样已过期，请重新核对") }
            recoveryPreflight = result; recoveryUptime = ProcessInfo.processInfo.systemUptime
        } catch is CancellationError { }
        catch { if source.matchesIdentity(store) { self.error = "恢复影响未核对：" + error.localizedDescription } }
    }
    private func inspectRecoveryModes() async {
        guard !busy, recoveryModesSupported, let source, source.matchesIdentity(store), let plan, let latest, ["needs_attention", "cancelled"].contains(latest.status) else { return }
        busy = true; recoveryModes = nil; recoveryModesUptime = nil; selectedRecoveryMode = nil; error = nil; defer { busy = false }; let started = ProcessInfo.processInfo.systemUptime
        do {
            let raw: [String: RPCValue] = try await ManagementClient(node: source.controller).call("maintenance.recovery.modes", ["task_id": .string(latest.id)])
            try Task.checkCancellation(); guard source.matchesIdentity(store), self.latest?.id == latest.id, self.latest?.status == latest.status, self.plan?.sha256 == plan.sha256, recoveryModesSupported else { return }
            let result = try MaintenanceRecoveryModes(raw: raw, original: plan, taskID: latest.id)
            guard result.lockMode == (latest.status == "cancelled" ? "reacquire" : "parent"), (0...30).contains(ProcessInfo.processInfo.systemUptime - started) else { throw ValidationError("恢复候选锁来源或读取时间不符，请重新读取") }
            recoveryModes = result; recoveryModesUptime = started
        } catch is CancellationError { }
        catch { if source.matchesIdentity(store) { self.error = "恢复模式未读取：" + error.localizedDescription } }
    }
    private func cancel() async {
        guard !busy, let latest, latest.canRequestCancel, source?.matchesIdentity(store) == true else { return }
        await store.cancelTask(latest); await load()
    }
}
