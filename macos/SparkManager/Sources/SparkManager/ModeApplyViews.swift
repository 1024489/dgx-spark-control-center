import SwiftUI
import SparkCore

private typealias ApplyState<Value> = SwiftUI.State<Value>

struct ModeReview: Identifiable {
    let id = UUID()
    let mode: ModeRevision
    let plan: ModePlan
    let controller: NodeConnection
    let connectionGeneration: UUID
    let receivedAt: Date
}

struct ModeReviewView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    @ApplyState private var error: String?
    let review: ModeReview

    private var canApply: Bool {
        store.capabilities?.executeModes == true && !store.submissionInFlight && store.pendingSubmission == nil && store.submissionStorageError == nil &&
        store.controlGeneration == review.connectionGeneration && review.plan.controlGeneration != nil &&
        store.capabilities?.controlGeneration == review.plan.controlGeneration && (0...120).contains(Date().timeIntervalSince(review.receivedAt)) &&
        store.modes.first(where: { $0.id == review.mode.id })?.revision == review.mode.revision && store.serviceCatalog?.registryRevision == review.mode.catalogRevision
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            Text("确认运行模式").font(.title2.bold()).accessibilityAddTraits(.isHeader)
            Text(review.mode.name + " · 修订 " + String(review.mode.revision)).font(.headline)
            Text("管理节点：" + review.controller.label).foregroundStyle(.secondary)
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    GroupBox("运行目标") {
                        VStack(alignment: .leading, spacing: 8) {
                            ForEach(review.mode.desired.keys.sorted(), id: \.self) { id in
                                HStack {
                                    Text(store.serviceCatalog?.services[id]?.label ?? id)
                                    Spacer(); Text(review.mode.desired[id] == "running" ? "运行" : "停止").foregroundStyle(.secondary)
                                }
                            }
                        }.padding(8)
                    }
                    GroupBox("变更步骤") {
                        VStack(alignment: .leading, spacing: 8) {
                            if review.plan.steps.isEmpty { Text("目标状态已匹配；应用时仍会排空并验证受管入口。") }
                            ForEach(review.plan.steps) { step in
                                Text(nodeLabel(step.node) + "：" + (step.action == "start" ? "启动 " : "停止 ") + (store.serviceCatalog?.services[step.service]?.label ?? step.service))
                            }
                        }.frame(maxWidth: .infinity, alignment: .leading).padding(8)
                    }
                    GroupBox("逐台资源预算（含预留）") {
                        VStack(alignment: .leading, spacing: 8) {
                            ForEach(review.plan.estimatedMemoryGib.keys.sorted(), id: \.self) { id in
                                HStack {
                                    Text(nodeLabel(id)); Spacer()
                                    if let value = review.plan.estimatedMemoryGib[id] { Text(value.formatted(.number.precision(.fractionLength(1))) + " GiB").monospacedDigit() }
                                    else { Text("预算未知") }
                                }
                            }
                        }.padding(8)
                    }
                    Text("切换期间暂停新增受管问答和视频请求，等待已有任务排空；验证模型与业务入口后恢复接入。执行前会重新检查实际状态。").font(.callout).foregroundStyle(.secondary)
                    Text("已受理任务由协调节点继续执行；关闭窗口不会取消任务。结果不明确时保留原请求，在主窗口查询。").font(.callout).foregroundStyle(.secondary)
                }
            }
            if store.capabilities?.executeModes != true {
                Text(store.capabilities?.controlMessage ?? "当前管理服务尚未接管模式执行，可以查看预览。").foregroundStyle(.secondary)
            } else if !canApply && !store.submissionInFlight { Text("预览、连接或控制状态已变化，或已有提交待确认；请处理后重新检查。").foregroundStyle(.orange) }
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            HStack {
                Button("返回") { dismiss() }.keyboardShortcut(.cancelAction)
                Spacer()
                if store.submissionInFlight { ProgressView().controlSize(.small) }
                Button("确认并应用") {
                    Task {
                        let accepted = await store.applyMode(review.mode, plan: review.plan, controller: review.controller, receivedAt: review.receivedAt, connectionGeneration: review.connectionGeneration)
                        if accepted { dismiss() } else { error = store.submissionNotice }
                    }
                }.buttonStyle(.borderedProminent).disabled(!canApply)
            }
        }.padding(24).frame(width: 680, height: 660)
    }

    private func nodeLabel(_ id: String) -> String { store.serviceCatalog?.nodes[id]?.label ?? id }
}

struct SubmissionRecoveryView: View {
    @EnvironmentObject var store: AppStore
    var showsGlobalNotice = false

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            if let submission = store.pendingSubmission {
                GroupBox {
                    VStack(alignment: .leading, spacing: 10) {
                        Label(submission.action.displayName + " · 提交待确认", systemImage: "clock.arrow.circlepath").font(.headline)
                        Text("管理节点：" + submission.controller.label).foregroundStyle(.secondary)
                        if !matches(submission) { Text("请切回原协调节点处理；当前连接不会查询或重试这次提交。").foregroundStyle(.orange) }
                        if submission.identity == nil { Text("旧记录缺少原认证身份，仅允许查询原任务，不自动重发或撤销。").foregroundStyle(.orange) }
                        HStack {
                            Button("查询原任务") { Task { await store.resolvePendingSubmission(expected: submission) } }
                            Button("重试原请求") { Task { await store.resolvePendingSubmission(allowSubmit: true, expected: submission) } }
                                .disabled(!permitsSubmit(submission))
                            Button("撤销未受理提交") { Task { await store.withdrawPendingSubmission(expected: submission) } }
                                .disabled(store.capabilities.map { !submission.permitsWithdrawal($0) } ?? true)
                            if store.submissionInFlight { ProgressView().controlSize(.small) }
                        }.disabled(store.submissionInFlight || !matches(submission) || store.submissionStorageError != nil)
                    }.frame(maxWidth: .infinity, alignment: .leading).padding(8)
                }
            }
            if let error = store.submissionStorageError { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            if showsGlobalNotice, let notice = store.submissionNotice { Text(notice).font(.callout).foregroundStyle(.secondary).textSelection(.enabled) }
        }
    }

    private func matches(_ submission: PendingSubmission) -> Bool {
        guard let node = store.config.nodes.first(where: { $0.id == store.config.controllerNodeId }) else { return false }
        return submission.matchesController(node)
    }

    private func permitsSubmit(_ submission: PendingSubmission) -> Bool {
        guard let capabilities = store.capabilities else { return false }
        return submission.permitsSubmit(capabilities) && (try? submission.validateForRetry(identity: capabilities.identity)) != nil &&
            (try? submission.validateCatalogRevision(store.serviceCatalog?.registryRevision)) != nil
    }
}
