import SwiftUI
import SparkCore

private typealias ModelViewState<Value> = SwiftUI.State<Value>

struct ModelValidationHistoryView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let context: AssessmentContext
    @ModelViewState private var tasks: [ManagedTask] = []
    @ModelViewState private var history: ModelValidationHistory?
    @ModelViewState private var loading = false
    @ModelViewState private var loaded = false
    @ModelViewState private var error: String?
    @ModelViewState private var verification = false
    @ModelViewState private var cleanupReview: ModelCleanupReview?
    @ModelViewState private var historyReadAt: Date?
    @ModelViewState private var recoveryRequestedID: String?
    private var validConnection: Bool {
        context.session == store.controlGeneration && (try? store.management().node) == context.controller && store.capabilities?.identity == context.identity
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text("GPU验证记录").font(.title2.bold()); Spacer()
                Button("新建GPU验证") { verification = true }.disabled(!validConnection || loading)
                Button("刷新记录") { Task { await refresh() } }.disabled(!validConnection || loading)
                Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction)
            }
            Text(context.recipe.name + " · 修订 \(context.recipe.revision)").font(.headline)
            if !validConnection { Text("连接或管理身份已变化，请关闭后重新打开。").foregroundStyle(.orange) }
            else {
                Text("记录来自最近100条管理任务。GPU加载、最小生成、清理及原入口恢复分别核对；通过验证仍需完成部署验收。").foregroundStyle(.secondary)
                if loading { ProgressView("正在核对原任务与回执…") }
                if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
                ScrollView {
                    VStack(alignment: .leading, spacing: 12) {
                        if loaded && tasks.isEmpty { Text("当前范围内尚无该修订的GPU验证记录。").foregroundStyle(.secondary) }
                        ForEach(tasks) { task in
                            HStack {
                                VStack(alignment: .leading) {
                                    Text(task.id).font(.caption.monospaced()).textSelection(.enabled)
                                    Text(taskStatus(task.status)).font(.caption).foregroundStyle(.secondary)
                                }
                                Spacer()
                                Button("核对原记录") { Task { await read(task) } }.accessibilityLabel("核对GPU原任务：" + task.id).disabled(loading)
                            }.padding(10).background(.quaternary.opacity(0.3), in: RoundedRectangle(cornerRadius: 8))
                        }
                        if let history {
                            GroupBox("所选原任务") {
                                VStack(alignment: .leading, spacing: 9) {
                                    Text(history.task.id).font(.caption.monospaced()).textSelection(.enabled)
                                    Text("节点：" + (store.serviceCatalog?.nodes[history.plan.nodeId]?.label ?? history.plan.nodeId))
                                    Text("父导入任务：" + history.plan.runtimeTaskId).font(.caption).textSelection(.enabled)
                                    if let report = history.report {
                                        Text(report.outcome == "model_inference_confirmed" ? "模型加载与最小生成已确认" : report.outcome == "cancelled" ? "验证已取消" : "验证未通过确认").font(.headline)
                                        LabeledContent("模型加载", value: report.modelLoaded ? "已确认" : "未确认")
                                        LabeledContent("最小推理", value: report.inferenceConfirmed ? "已确认" : "未确认")
                                        LabeledContent("隔离清理", value: report.cleanupConfirmed ? "已确认" : "未确认")
                                        LabeledContent("原入口恢复", value: report.entryRestored ? "已确认" : "未确认")
                                        Text("验证时间：" + Date(timeIntervalSince1970: report.checkedAt).formatted(date: .abbreviated, time: .standard)).font(.caption)
                                        if Date().timeIntervalSince1970 > report.expiresAt { Text("该验证证据已过期，记录仍保留。").font(.caption).foregroundStyle(.orange) }
                                        if let reason = report.reason { Text("原因：" + reason).font(.caption).textSelection(.enabled) }
                                    } else {
                                        Text(history.task.status == "needs_attention" ? "原任务待核查，清理与入口恢复尚未确认。" : "原任务尚无完成报告。").foregroundStyle(.orange)
                                        Text(history.hasProbeIntent ? "已有原GPU动作意图，不能据此认定模型已加载或生成成功。" : "尚无GPU动作意图记录。").font(.caption).foregroundStyle(.secondary)
                                    }
                                    Text("部署尚未验证。").font(.caption).foregroundStyle(.secondary)
                                    if history.task.status == "needs_attention", let historyReadAt {
                                        if recoveryRequestedID == history.task.id { Text("原恢复请求已受理，请刷新原任务确认结果。").foregroundStyle(.secondary) }
                                        Button("申请恢复原GPU任务") { cleanupReview = ModelCleanupReview(history: history, context: context, receivedAt: historyReadAt) }
                                            .disabled(loading || recoveryRequestedID == history.task.id || store.capabilities?.recoverRecipeModel != true || store.capabilities?.role != "admin" || store.pendingSubmission != nil || store.submissionStorageError != nil || store.submissionInFlight)
                                    }
                                }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
                            }
                        }
                    }
                }
            }
        }.padding(24).frame(width: 800, height: 720).task { await refresh() }
        .sheet(isPresented: $verification, onDismiss: { Task { await refresh() } }) { ModelVerificationView(context: context).environmentObject(store) }
        .sheet(item: $cleanupReview) { review in ModelCleanupReviewView(review: review) { recoveryRequestedID = review.history.task.id }.environmentObject(store) }
    }
    private func refresh() async {
        guard validConnection, !loading else { return }; loading = true; defer { loading = false }
        history = nil; historyReadAt = nil; error = nil; loaded = false; tasks = []
        do {
            let values: [ManagedTask] = try await ManagementClient(node: context.controller).call("tasks.list", ["limit": .int(100)])
            guard validConnection else { return }
            guard Set(values.map(\.id)).count == values.count else { throw ValidationError("GPU历史包含重复任务编号") }
            tasks = values.filter { $0.action == "verify_recipe_model" && $0.payload["recipe_id"] == .string(context.recipe.id) && $0.payload["revision"] == .int(context.recipe.revision) }; loaded = true
        } catch { if validConnection { self.error = error.localizedDescription } }
    }
    private func read(_ listed: ManagedTask) async {
        guard validConnection, !loading else { return }; loading = true; defer { loading = false }; history = nil; error = nil
        do {
            let client = ManagementClient(node: context.controller)
            let task: ManagedTask = try await client.call("tasks.get", ["task_id": .string(listed.id)])
            let values: [String: RPCValue] = try await client.call("tasks.result", ["task_id": .string(listed.id)])
            guard validConnection else { return }
            guard task.id == listed.id, task.actor == listed.actor, task.idemKey == listed.idemKey, task.payload == listed.payload else { throw ValidationError("所选GPU原任务身份发生变化") }
            history = try ModelValidationHistory(task: task, checkpoints: values, recipe: context.recipe)
            historyReadAt = Date()
        } catch { if validConnection { self.error = error.localizedDescription } }
    }
}
