import SwiftUI
import SparkCore

private typealias ModelActionState<Value> = SwiftUI.State<Value>

struct ModelCleanupReview: Identifiable {
    let id = UUID()
    let history: ModelValidationHistory
    let context: AssessmentContext
    let receivedAt: Date
}

struct ModelCleanupReviewView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let review: ModelCleanupReview
    let onAccepted: () -> Void
    @ModelActionState private var submitting = false
    @ModelActionState private var error: String?
    private func canSubmit(_ now: Date) -> Bool {
        review.context.session == store.controlGeneration && (try? store.management().node) == review.context.controller && store.capabilities?.identity == review.context.identity &&
        store.capabilities?.role == "admin" && store.capabilities?.modelRecoveryRequests == true && store.capabilities?.recoverRecipeModel == true &&
        store.pendingSubmission == nil && store.submissionStorageError == nil && !store.submissionInFlight && !submitting && (0...120).contains(now.timeIntervalSince(review.receivedAt))
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("恢复原GPU任务").font(.title2.bold()).accessibilityAddTraits(.isHeader)
            Text(review.history.task.id).font(.caption.monospaced()).textSelection(.enabled)
            Text("仅查询和清理原隔离容器；确认清理后恢复原视频入口。不会重新创建或加载模型。").foregroundStyle(.secondary)
            Text("请求受理后仍需核对原任务结果。清理或入口回执未知时，原资源锁与暂停状态继续保留。").foregroundStyle(.secondary)
            if let error { Text(error).foregroundStyle(.orange) }
            TimelineView(.periodic(from: .now, by: 1)) { timeline in
                HStack {
                    Button("返回") { dismiss() }.keyboardShortcut(.cancelAction).disabled(submitting)
                    Spacer()
                    Button("确认申请原GPU恢复") {
                        Task {
                            guard canSubmit(Date()) else { return }; submitting = true; defer { submitting = false }
                            if await store.submitModelRecovery(review) { onAccepted(); dismiss() }
                            else { error = store.submissionNotice }
                        }
                    }.buttonStyle(.borderedProminent).disabled(!canSubmit(timeline.date))
                }
            }
        }.padding(24).frame(width: 660)
    }
}

struct ModelVerificationView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let context: AssessmentContext
    @ModelActionState private var parents: [ManagedTask] = []
    @ModelActionState private var parentID = ""
    @ModelActionState private var plan: ModelValidationPlan?
    @ModelActionState private var receivedAt: Date?
    @ModelActionState private var loading = false
    @ModelActionState private var submitting = false
    @ModelActionState private var error: String?
    private var validConnection: Bool { context.session == store.controlGeneration && (try? store.management().node) == context.controller && store.capabilities?.identity == context.identity }
    private func canSubmit(_ now: Date) -> Bool {
        guard validConnection, !loading, !submitting, let plan, let receivedAt else { return false }
        return store.capabilities?.modelVerifications == true && store.capabilities?.verifyRecipeModel == true && store.capabilities?.role == "admin" &&
            plan.runtimeTaskId == parentID && plan.runtimePlan.assessmentPlan.filePlan.catalogRevision == store.serviceCatalog?.registryRevision &&
            now.timeIntervalSince1970 <= plan.expiresAt && (0...120).contains(now.timeIntervalSince(receivedAt)) &&
            store.pendingSubmission == nil && store.submissionStorageError == nil && !store.submissionInFlight
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("GPU模型与最小推理验证").font(.title2.bold()).accessibilityAddTraits(.isHeader)
            Text(context.recipe.name + " · 修订 \(context.recipe.revision)").font(.headline)
            Text("任务会暂停所选节点的视频入口并等待队列排空，再创建固定来源的隔离容器，加载原目标参数并运行一次最小生成。结束后清理容器并恢复原入口。").foregroundStyle(.secondary)
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    Button("刷新原导入任务") { Task { await refresh() } }.disabled(!validConnection || loading || submitting)
                    if loading { ProgressView("正在核对原证据…") }
                    if parents.isEmpty { Text("最近100项任务内尚无此修订成功的运行时验证，请先完成平台检查与必需包导入。").foregroundStyle(.secondary) }
                    else {
                        Picker("引用原导入任务", selection: $parentID) {
                            ForEach(parents) { task in Text(String(task.id.prefix(8))).tag(task.id) }
                        }.disabled(loading || submitting || !validConnection)
                        Button("预览GPU验证") { Task { await preview() } }.disabled(!validConnection || loading || submitting || parentID.isEmpty)
                    }
                    if let plan {
                        GroupBox("已核对的验证范围") {
                            VStack(alignment: .leading, spacing: 9) {
                                Text("节点：" + (store.serviceCatalog?.nodes[plan.nodeId]?.label ?? plan.nodeId))
                                Text("上下文：" + scalar(plan.spec.profile, key: "max_model_len"))
                                Text("引擎内存比例：" + scalar(plan.spec.profile, key: "gpu_memory_utilization"))
                                Text("最小生成：1 + 1，最多8个Token；不开放模型服务入口。").font(.callout)
                                Text("资源准入将在执行前和运行中检查。验证通过仍需完成部署验收。").font(.caption).foregroundStyle(.secondary)
                                Text("父证据有效至 " + Date(timeIntervalSince1970: plan.expiresAt).formatted(date: .abbreviated, time: .standard)).font(.caption)
                            }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
                        }
                    }
                }.frame(maxWidth: .infinity, alignment: .leading)
            }
            if store.capabilities?.verifyRecipeModel != true { Text("GPU验证执行当前关闭，仍可核对原任务与历史记录。").foregroundStyle(.secondary) }
            if !validConnection { Text("连接或认证身份已变化，请关闭后重新打开。").foregroundStyle(.orange) }
            if store.pendingSubmission != nil { Text("已有待确认请求，请先查询或处理原编号。").foregroundStyle(.orange) }
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            TimelineView(.periodic(from: .now, by: 1)) { timeline in
                HStack {
                    Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction).disabled(submitting); Spacer()
                    Button("确认开始GPU验证") {
                        Task {
                            guard canSubmit(Date()), let plan, let receivedAt else { return }; submitting = true; defer { submitting = false }
                            if await store.submitModel(plan, context: context, runtimeTaskID: parentID, receivedAt: receivedAt) { dismiss() }
                            else { error = store.submissionNotice }
                        }
                    }.buttonStyle(.borderedProminent).disabled(!canSubmit(timeline.date))
                }
            }
        }.padding(24).frame(width: 800, height: 680).task { await refresh() }
        .onChange(of: parentID) { _, _ in plan = nil; receivedAt = nil }
    }
    private func scalar(_ profile: [String: RPCValue], key: String) -> String {
        guard case let .object(args)? = profile["engine_args"] else { return "未知" }
        switch args[key] { case let .int(value)?: return String(value); case let .number(value)?: return String(value); default: return "未知" }
    }
    private func refresh() async {
        guard validConnection, !loading, !submitting else { return }; loading = true; defer { loading = false }; plan = nil; receivedAt = nil; error = nil; parents = []
        do {
            let tasks: [ManagedTask] = try await ManagementClient(node: context.controller).call("tasks.list", ["limit": .int(100)])
            guard validConnection else { return }
            guard Set(tasks.map(\.id)).count == tasks.count else { throw ValidationError("原导入任务包含重复编号") }
            parents = tasks.filter { $0.action == "verify_recipe_runtime" && $0.status == "succeeded" && $0.payload["recipe_id"] == .string(context.recipe.id) && $0.payload["revision"] == .int(context.recipe.revision) }
            if !parents.contains(where: { $0.id == parentID }) { parentID = parents.first?.id ?? "" }
        } catch { if validConnection { self.error = error.localizedDescription } }
    }
    private func preview() async {
        guard validConnection, !loading, !submitting, let selected = parents.first(where: { $0.id == parentID }) else { return }
        loading = true; defer { loading = false }; plan = nil; receivedAt = nil; error = nil
        do {
            let client = ManagementClient(node: context.controller)
            let task: ManagedTask = try await client.call("tasks.get", ["task_id": .string(selected.id)])
            let parent: RecipeRuntimeTaskResult = try await client.call("tasks.result", ["task_id": .string(selected.id)])
            guard validConnection, selected.id == parentID else { return }
            guard task.id == selected.id, task.actor == selected.actor, task.idemKey == selected.idemKey, task.payload == selected.payload, task.status == "succeeded" else { throw ValidationError("原导入任务已变化") }
            try parent.plan.validateHistory(recipe: context.recipe)
            guard let report = try parent.validatedResult(for: task), parent.plan.version == 2, report.outcome == "required_imports_confirmed", !report.isExpired() else { throw ValidationError("请先完成此修订的新鲜必需包验证") }
            let value: ModelValidationPlan = try await client.call("recipes.model.preview", ["recipe_id": .string(context.recipe.id), "revision": .int(context.recipe.revision), "runtime_task_id": .string(task.id)])
            guard validConnection, selected.id == parentID else { return }
            try value.validate(recipe: context.recipe, catalogRevision: store.serviceCatalog?.registryRevision, runtimeTaskID: task.id)
            guard value.runtimePlan.planSha256 == parent.plan.planSha256, value.expiresAt == report.expiresAt else { throw ValidationError("GPU预览没有引用所选原导入证据") }
            plan = value; receivedAt = Date()
        } catch { if validConnection { self.error = error.localizedDescription } }
    }
}

struct ModelTaskResultView: View {
    let history: ModelValidationHistory
    var body: some View {
        GroupBox("原GPU任务结果") {
            VStack(alignment: .leading, spacing: 9) {
                Text("节点：" + history.plan.nodeId).font(.caption)
                if let result = history.report {
                    Text(result.outcome == "model_inference_confirmed" ? "模型加载与最小生成已确认" : result.outcome == "cancelled" ? "验证已取消" : "验证未通过确认").font(.headline)
                    LabeledContent("模型加载", value: result.modelLoaded ? "已确认" : "未确认")
                    LabeledContent("最小推理", value: result.inferenceConfirmed ? "已确认" : "未确认")
                    LabeledContent("隔离清理", value: result.cleanupConfirmed ? "已确认" : "未确认")
                    LabeledContent("原入口恢复", value: result.entryRestored ? "已确认" : "未确认")
                    if let reason = result.reason { Text("原因：" + reason).font(.caption).textSelection(.enabled) }
                } else { Text(history.task.status == "needs_attention" ? "原GPU动作或清理待核查，原资源锁及暂停状态保留。" : "尚无原GPU完成报告。").foregroundStyle(.orange) }
                Text("部署尚未验证。").font(.caption).foregroundStyle(.secondary)
            }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
        }
    }
}
