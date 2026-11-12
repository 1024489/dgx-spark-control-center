import SwiftUI
import SparkCore

private typealias RuntimeState<Value> = SwiftUI.State<Value>

struct RuntimeCleanupReview: Identifiable {
    let id = UUID()
    let task: ManagedTask
    let plan: RecipeRuntimePlan
    let controller: NodeConnection
    let session: UUID
    let identity: String
    let receivedAt: Date
}

struct RuntimeCleanupReviewView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let review: RuntimeCleanupReview
    let onAccepted: () -> Void
    @RuntimeState private var submitting = false
    @RuntimeState private var error: String?
    private func canSubmit(_ now: Date) -> Bool {
        review.session == store.controlGeneration && (try? store.management().node) == review.controller && store.capabilities?.identity == review.identity &&
            store.capabilities?.role == "admin" && store.capabilities?.runtimeRecoveryRequests == true && store.capabilities?.recoverRecipeRuntime == true &&
            store.pendingSubmission == nil && !store.submissionInFlight && store.submissionStorageError == nil && !submitting && (0...120).contains(now.timeIntervalSince(review.receivedAt))
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("恢复原隔离容器清理").font(.title2.bold())
            Text("原任务 " + review.task.id).font(.caption.monospaced()).textSelection(.enabled)
            Text("参与节点：" + review.plan.nodes.keys.sorted().joined(separator: "、"))
            Text("仅核对并清理原任务留下的隔离容器，不重新创建或启动容器。请求已受理仍需等待原节点回执确认；结果未知时继续保留原资源锁。").foregroundStyle(.secondary)
            if let error { Text(error).foregroundStyle(.orange) }
            TimelineView(.periodic(from: .now, by: 1)) { timeline in
                HStack {
                    Button("返回") { dismiss() }.keyboardShortcut(.cancelAction).disabled(submitting)
                    Spacer()
                    Button("确认申请原清理恢复") {
                        Task {
                            guard canSubmit(Date()) else { return }
                            submitting = true; defer { submitting = false }
                            if await store.submitRuntimeRecovery(review) { onAccepted(); dismiss() }
                            else { error = store.submissionNotice }
                        }
                    }.buttonStyle(.borderedProminent).disabled(!canSubmit(timeline.date))
                }
            }
        }.padding(24).frame(width: 640)
    }
}

struct RecipeRuntimeView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let context: AssessmentContext
    @RuntimeState private var assessments: [RecipeAssessmentSummary] = []
    @RuntimeState private var history: [ManagedTask] = []
    @RuntimeState private var assessmentID = ""
    @RuntimeState private var plan: RecipeRuntimePlan?
    @RuntimeState private var receivedAt: Date?
    @RuntimeState private var report: RecipeRuntimeReport?
    @RuntimeState private var loaded = false
    @RuntimeState private var loading = false
    @RuntimeState private var submitting = false
    @RuntimeState private var error: String?

    private var validConnection: Bool { context.session == store.controlGeneration && (try? store.management().node) == context.controller && store.capabilities?.identity == context.identity }
    private func canSubmit(_ now: Date) -> Bool {
        guard validConnection, loaded, !loading, !submitting, let plan, let receivedAt, let caps = store.capabilities else { return false }
        return (0...120).contains(now.timeIntervalSince(receivedAt)) && now.timeIntervalSince1970 <= plan.expiresAt &&
            caps.verifyRecipeRuntime == true && caps.role == "admin" && caps.runtimePlanVersions?.contains(plan.version) == true &&
            plan.assessmentTaskId == assessmentID && plan.assessmentPlan.filePlan.catalogRevision == store.serviceCatalog?.registryRevision &&
            store.pendingSubmission == nil && store.submissionStorageError == nil && !store.submissionInFlight
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("运行时依赖验证").font(.title2.bold()).accessibilityAddTraits(.isHeader)
            Text(context.recipe.name + " · 修订 \(context.recipe.revision)").font(.headline)
            Text("在固定镜像的独立容器中导入软件包，完成后清理该容器。此阶段不加载模型、不申请GPU。").foregroundStyle(.secondary)
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    GroupBox("验证范围") {
                        VStack(alignment: .leading, spacing: 10) {
                            Button("刷新平台记录与任务") { Task { await refresh() } }.disabled(loading || submitting || !validConnection)
                            if loading { ProgressView().controlSize(.small) }
                            if loaded && assessments.isEmpty { Text("此修订尚无可引用的平台检查，请先完成平台检查。").foregroundStyle(.secondary) }
                            if !assessments.isEmpty {
                                Picker("引用平台检查", selection: $assessmentID) {
                                    ForEach(assessments) { item in Text(String(item.taskId.prefix(8)) + (item.expired == true ? " · 已过期" : " · 仍需运行验证")).tag(item.taskId) }
                                }.disabled(loading || submitting)
                                Button("核对隔离验证范围") { Task { await loadPlan() } }.disabled(loading || submitting || !validConnection)
                                if let selected = assessments.first(where: { $0.taskId == assessmentID }) {
                                    TimelineView(.periodic(from: .now, by: 1)) { timeline in
                                        if selected.expiresAt.map({ timeline.date.timeIntervalSince1970 > $0 }) != false { Text("所选平台证据已过期，请先重新运行平台检查。").font(.caption).foregroundStyle(.orange) }
                                    }
                                }
                            }
                            if let plan {
                                Text("参与节点：" + plan.nodes.keys.sorted().joined(separator: "、")).font(.headline)
                                if let requirements = plan.requirements {
                                    ForEach(requirements.nodes.keys.sorted(), id: \.self) { node in
                                        let spec = requirements.nodes[node]!
                                        Text(node + " · " + spec.backend + " · 必需：" + spec.requiredPackages.joined(separator: "、")).font(.callout)
                                        if !spec.optionalPackages.isEmpty { Text("可选：" + spec.optionalPackages.joined(separator: "、")).font(.caption).foregroundStyle(.secondary) }
                                    }
                                } else { Text("历史四包规则：vLLM、Torch、Transformers、Ray均须完整导入。").font(.callout) }
                                Text("平台证据有效至 " + Date(timeIntervalSince1970: plan.expiresAt).formatted(date: .abbreviated, time: .standard)).font(.caption).foregroundStyle(.secondary)
                            }
                        }.padding(6).frame(maxWidth: .infinity, alignment: .leading)
                    }
                    GroupBox("最近100项任务中的本修订记录") {
                        VStack(alignment: .leading, spacing: 10) {
                            if loaded && history.isEmpty { Text("最近任务中尚无此修订的运行时验证。").foregroundStyle(.secondary) }
                            ForEach(history) { item in
                                HStack {
                                    Text(String(item.id.prefix(8)) + " · " + taskStatus(item.status))
                                    Spacer()
                                    Button("查看运行时报告") { Task { await loadReport(item) } }.accessibilityLabel("查看运行时报告：" + String(item.id.prefix(8)))
                                        .disabled(loading || submitting || !validConnection || !["succeeded", "failed", "cancelled"].contains(item.status))
                                }
                            }
                        }.padding(6).frame(maxWidth: .infinity, alignment: .leading)
                    }
                    if let report { RuntimeResultView(result: report) }
                }.frame(maxWidth: .infinity, alignment: .leading)
            }
            if store.capabilities?.verifyRecipeRuntime != true { Text("运行时执行当前关闭。历史报告仍可读取；新验证需在控制权交接及隔离检查就绪后执行。").foregroundStyle(.secondary) }
            if !validConnection { Text("连接或认证身份已变化，请重新打开。").foregroundStyle(.orange) }
            if store.pendingSubmission != nil { Text("已有待确认提交，请先处理原请求。").foregroundStyle(.orange) }
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            TimelineView(.periodic(from: .now, by: 1)) { timeline in
                HStack {
                    Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction).disabled(submitting)
                    Spacer()
                    if submitting { ProgressView().controlSize(.small) }
                    Button("确认验证运行时依赖") { Task { await submit() } }.buttonStyle(.borderedProminent).disabled(!canSubmit(timeline.date))
                }
            }
        }.padding(24).frame(width: 800, height: 720).task { await refresh() }
        .onChange(of: assessmentID) { _, _ in plan = nil; receivedAt = nil }
    }
    private func refresh() async {
        guard validConnection, !loading, !submitting else { return }
        loading = true; defer { loading = false }; loaded = false; plan = nil; receivedAt = nil; error = nil
        do {
            let client = ManagementClient(node: context.controller)
            let items: [RecipeAssessmentSummary] = try await client.call("recipes.assessments", ["recipe_id": .string(context.recipe.id), "revision": .int(context.recipe.revision)])
            let tasks: [ManagedTask] = try await client.call("tasks.list", ["limit": .int(100)])
            guard validConnection else { return }
            for item in items { try item.validate(recipe: context.recipe) }
            guard Set(items.map(\.id)).count == items.count, Set(tasks.map(\.id)).count == tasks.count else { throw ValidationError("平台或任务记录包含重复编号") }
            assessments = items.filter { $0.status == "succeeded" && $0.outcome == "requires_validation" }
            if !assessments.contains(where: { $0.taskId == assessmentID }) { assessmentID = assessments.first?.taskId ?? "" }
            history = tasks.filter { $0.action == "verify_recipe_runtime" && $0.payload["recipe_id"] == .string(context.recipe.id) && $0.payload["revision"] == .int(context.recipe.revision) }
            loaded = true
        } catch { if validConnection { self.error = "记录读取未完成：" + error.localizedDescription } }
    }
    private func loadPlan() async {
        guard validConnection, loaded, !loading, !submitting, let selected = assessments.first(where: { $0.taskId == assessmentID }) else { return }
        loading = true; defer { loading = false }; plan = nil; receivedAt = nil; error = nil
        do {
            let value: RecipeRuntimePlan = try await ManagementClient(node: context.controller).call("recipes.runtime.preview", ["recipe_id": .string(context.recipe.id), "revision": .int(context.recipe.revision), "assessment_task_id": .string(selected.taskId)])
            guard validConnection, selected.taskId == assessmentID else { return }
            try value.validate(recipe: context.recipe, catalogRevision: store.serviceCatalog?.registryRevision, assessmentTaskID: selected.taskId)
            guard value.expiresAt == selected.expiresAt else { throw ValidationError("平台记录有效期与运行时预览不符") }
            plan = value; receivedAt = Date()
        } catch { if validConnection { self.error = error.localizedDescription } }
    }
    private func loadReport(_ listed: ManagedTask) async {
        guard validConnection, !loading, !submitting else { return }
        loading = true; defer { loading = false }; report = nil; error = nil
        do {
            let client = ManagementClient(node: context.controller)
            let task: ManagedTask = try await client.call("tasks.get", ["task_id": .string(listed.id)])
            let value: RecipeRuntimeTaskResult = try await client.call("tasks.result", ["task_id": .string(listed.id)])
            guard validConnection else { return }
            guard task.id == listed.id, task.actor == listed.actor, task.idemKey == listed.idemKey, task.payload == listed.payload else { throw ValidationError("所选原任务发生变化") }
            try value.plan.validateHistory(recipe: context.recipe)
            report = try value.validatedResult(for: task)
            if report == nil { error = "该任务尚无完成报告，请到任务中心查看原记录。" }
        } catch { if validConnection { self.error = error.localizedDescription } }
    }
    private func submit() async {
        guard let plan, let receivedAt, canSubmit(Date()) else { return }
        submitting = true; defer { submitting = false }
        if await store.submitRuntime(plan, recipe: context.recipe, assessmentTaskID: assessmentID, controller: context.controller, receivedAt: receivedAt, connectionGeneration: context.session, identity: context.identity) { dismiss() }
        else { error = store.submissionNotice }
    }
}

struct RuntimeResultView: View {
    let result: RecipeRuntimeReport
    var body: some View {
        GroupBox("运行时报告") {
            VStack(alignment: .leading, spacing: 12) {
                Text(result.outcome == "required_imports_confirmed" ? "必需依赖导入通过" : result.outcome == "imports_confirmed" ? "历史四包导入通过" : result.outcome == "cancelled" ? "验证已取消" : "依赖导入未通过确认").font(.headline)
                Text("模型加载、GPU推理和部署均未验证。").foregroundStyle(.secondary)
                TimelineView(.periodic(from: .now, by: 1)) { timeline in Text("报告规则 \(result.version) · " + (result.isExpired(now: timeline.date) ? "证据已过期" : "证据快照")).font(.caption).foregroundStyle(.secondary) }
                if let reason = result.reason { Text(reason).font(.caption).foregroundStyle(.orange) }
                ForEach(result.nodes.keys.sorted(), id: \.self) { node in
                    let record = result.nodes[node]!
                    VStack(alignment: .leading, spacing: 6) {
                        Text(node).font(.headline)
                        if let value = record.value {
                            Text("原探针：" + (value.status == "succeeded" ? "四包导入成功" : "失败 · " + (value.reason ?? "未确认"))).font(.callout)
                            Text("隔离容器清理已确认 · Python " + (value.python ?? "未确认") + " · CUDA编译声明 " + (value.torchCUDA ?? "未确认")).font(.caption).foregroundStyle(.secondary)
                            if let check = result.dependencyChecks?[node] {
                                Text("必需依赖：" + (check.status == "passed" ? "通过" : check.status == "failed" ? "未通过" : "未确认")).font(.callout)
                                if let missing = check.requiredUnavailable, !missing.isEmpty { Text("必需项不可用：" + missing.joined(separator: "、")).font(.caption).foregroundStyle(.orange) }
                                if let missing = check.optionalUnavailable, !missing.isEmpty { Text("可选项不可用：" + missing.joined(separator: "、")).font(.caption).foregroundStyle(.secondary) }
                            }
                            ForEach(value.packages.keys.sorted(), id: \.self) { name in
                                let package = value.packages[name]!
                                Text(name + "：" + (package.imported ? "已导入 · " + (package.version ?? "版本未确认") : "导入失败 · " + (package.error ?? "未确认"))).font(.caption)
                            }
                        } else { Text("节点已拒绝执行，未确认依赖。").font(.callout).foregroundStyle(.secondary) }
                    }
                }
            }.padding(6).frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}
