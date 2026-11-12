import SwiftUI
import SparkCore

private typealias AssessmentState<Value> = SwiftUI.State<Value>

struct AssessmentContext: Identifiable {
    let id = UUID()
    let recipe: ModelRecipe
    let controller: NodeConnection
    let session: UUID
    let identity: String
}

struct RecipeAssessmentView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let context: AssessmentContext
    @AssessmentState private var baselines: [WeightBaselineSummary] = []
    @AssessmentState private var history: [RecipeAssessmentSummary] = []
    @AssessmentState private var loaded = false
    @AssessmentState private var baselineID = ""
    @AssessmentState private var plan: RecipeAssessmentPlan?
    @AssessmentState private var receivedAt: Date?
    @AssessmentState private var report: RecipeAssessmentResult?
    @AssessmentState private var reportTaskID: String?
    @AssessmentState private var loading = false
    @AssessmentState private var submitting = false
    @AssessmentState private var error: String?

    private var validConnection: Bool {
        context.session == store.controlGeneration && (try? store.management().node) == context.controller && store.capabilities?.identity == context.identity
    }
    private func freshPreview(at now: Date) -> Bool { receivedAt.map { (0...120).contains(now.timeIntervalSince($0)) } == true }
    private func canSubmit(at now: Date) -> Bool {
        validConnection && loaded && !loading && !submitting && freshPreview(at: now) && store.capabilities?.assessRecipes == true &&
        store.capabilities?.role == "admin" && store.pendingSubmission == nil && store.submissionStorageError == nil && !store.submissionInFlight &&
        plan?.filePlan.catalogRevision == store.serviceCatalog?.registryRevision && plan?.baselineTaskId == baselineID && plan != nil
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("配方平台检查").font(.title2.bold()).accessibilityAddTraits(.isHeader)
            Text(context.recipe.name + " · 配方修订 \(context.recipe.revision)").font(.headline)
            Text("引用完整文件基线，复核节点、镜像和软件声明。检查完成后仍需隔离模型验证。").foregroundStyle(.secondary)
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    previewSection
                    historySection
                    if let report {
                        GroupBox("报告快照 · " + String((reportTaskID ?? "").prefix(8))) {
                            AssessmentResultView(result: report).padding(6)
                        }
                    }
                }.frame(maxWidth: .infinity, alignment: .leading)
            }
            if !validConnection { Text("连接或认证身份已变化，请关闭后重新打开。").foregroundStyle(.orange) }
            if store.pendingSubmission != nil { Text("已有待确认提交，请先处理原请求。").foregroundStyle(.orange) }
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            TimelineView(.periodic(from: .now, by: 1)) { timeline in
                VStack(alignment: .leading, spacing: 8) {
                    if plan != nil && !freshPreview(at: timeline.date) { Text("本次确认已过期，请重新核对检查范围。").foregroundStyle(.orange) }
                    HStack {
                        Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction).disabled(submitting)
                        Spacer()
                        if submitting { ProgressView().controlSize(.small) }
                        Button("确认开始平台检查") { Task { await submit() } }.buttonStyle(.borderedProminent).disabled(!canSubmit(at: timeline.date))
                    }
                }
            }
        }.padding(24).frame(width: 780, height: 700)
        .task { await refresh() }
        .onChange(of: baselineID) { _, _ in plan = nil; receivedAt = nil; error = nil }
    }

    private var previewSection: some View {
        GroupBox("开始检查") {
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Button("刷新基线与记录") { Task { await refresh() } }.disabled(loading || submitting || !validConnection)
                    if loading { ProgressView().controlSize(.small) }
                }
                if loaded && !baselines.isEmpty {
                    Picker("完整本地基线", selection: $baselineID) {
                        ForEach(baselines) { baseline in
                            Text(Date(timeIntervalSince1970: baseline.completedAt).formatted(date: .abbreviated, time: .standard) + " · " + String(baseline.taskId.prefix(8))).tag(baseline.taskId)
                        }
                    }.disabled(loading || submitting)
                    Button("核对检查范围") { Task { await loadPlan() } }.disabled(loading || submitting || !validConnection)
                } else if loaded {
                    Text("此来源尚无完整基线，请先在“文件校验与基线”中建立记录。").foregroundStyle(.secondary)
                }
                if let plan {
                    Text("引用基线 \(plan.filePlan.fileCount) 个文件 · " + ByteCountFormatter.string(fromByteCount: Int64(plan.filePlan.totalBytes), countStyle: .file)).font(.headline)
                    Text("参与节点：" + plan.filePlan.nodes.keys.sorted().map { store.serviceCatalog?.nodes[$0]?.label ?? $0 }.joined(separator: "、"))
                    Text("检查规则 \(plan.rulesVersion) · 登记目录修订 \(plan.filePlan.catalogRevision)").font(.caption).foregroundStyle(.secondary)
                    Text("本次读取模型配置、文件身份及平台声明；已有权重内容摘要用于引用核对。").font(.caption).foregroundStyle(.secondary)
                }
            }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
        }
    }

    private var historySection: some View {
        GroupBox("此配方修订的检查记录") {
            VStack(alignment: .leading, spacing: 10) {
                if !loaded { Text("尚未完成记录读取。").foregroundStyle(.secondary) }
                else if history.isEmpty { Text("尚无平台检查记录。").foregroundStyle(.secondary) }
                ForEach(history) { item in
                    HStack(alignment: .top) {
                        VStack(alignment: .leading, spacing: 3) {
                            Text(Date(timeIntervalSince1970: item.createdAt).formatted(date: .abbreviated, time: .standard) + " · " + String(item.taskId.prefix(8))).font(.subheadline)
                            Text(taskStatus(item.status) + (item.outcome == "blocked" ? " · 存在阻塞项" : item.outcome == "requires_validation" ? " · 仍需验证" : "") + (item.expired == true ? " · 证据已过期" : "")).font(.caption).foregroundStyle(.secondary)
                        }
                        Spacer()
                        Button("查看报告") { Task { await loadReport(item) } }.accessibilityLabel("查看平台报告：" + String(item.taskId.prefix(8)))
                            .disabled(item.status != "succeeded" || loading || submitting || !validConnection)
                    }
                }
            }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
        }
    }

    private func refresh() async {
        guard validConnection, !loading, !submitting else { return }
        loading = true; defer { loading = false }; loaded = false; plan = nil; receivedAt = nil; error = nil
        do {
            let params: [String: RPCValue] = ["recipe_id": .string(context.recipe.id), "revision": .int(context.recipe.revision)]
            let client = ManagementClient(node: context.controller)
            let bases: [WeightBaselineSummary] = try await client.call("models.weights.baselines", params)
            let items: [RecipeAssessmentSummary] = try await client.call("recipes.assessments", params)
            guard validConnection else { return }
            for value in bases { try value.validate(recipe: context.recipe) }
            for value in items { try value.validate(recipe: context.recipe) }
            guard Set(bases.map(\.taskId)).count == bases.count, Set(items.map(\.taskId)).count == items.count else { throw ValidationError("基线或平台历史包含重复身份") }
            baselines = bases; history = items
            if !bases.contains(where: { $0.taskId == baselineID }) { baselineID = bases.first?.taskId ?? "" }
            loaded = true
        } catch { if validConnection { self.error = "基线与记录读取未完成：" + error.localizedDescription } }
    }

    private func loadPlan() async {
        guard validConnection, loaded, !loading, !submitting, let baseline = baselines.first(where: { $0.taskId == baselineID }) else { return }
        let selected = baselineID; loading = true; defer { loading = false }; plan = nil; receivedAt = nil; error = nil
        do {
            try baseline.validate(recipe: context.recipe)
            let value: RecipeAssessmentPlan = try await ManagementClient(node: context.controller).call("recipes.assessment.preview", ["recipe_id": .string(context.recipe.id), "revision": .int(context.recipe.revision), "baseline_task_id": .string(selected)])
            guard validConnection, selected == baselineID else { return }
            try value.validate(recipe: context.recipe, catalogRevision: store.serviceCatalog?.registryRevision, baselineTaskID: selected)
            plan = value; receivedAt = Date()
        } catch { if validConnection { self.error = error.localizedDescription } }
    }

    private func loadReport(_ summary: RecipeAssessmentSummary) async {
        guard validConnection, !loading, !submitting else { return }
        loading = true; defer { loading = false }; report = nil; reportTaskID = nil; error = nil
        do {
            let client = ManagementClient(node: context.controller)
            let task: ManagedTask = try await client.call("tasks.get", ["task_id": .string(summary.taskId)])
            let value: RecipeAssessmentTaskResult = try await client.call("tasks.result", ["task_id": .string(summary.taskId)])
            guard validConnection else { return }
            try value.plan.validateHistory(recipe: context.recipe)
            guard task.id == summary.taskId, task.status == "succeeded", let result = try value.validatedResult(for: task),
                  result.baselineTaskId == summary.baselineTaskId, result.report.outcome == summary.outcome else { throw ValidationError("平台报告与原历史任务不符") }
            report = result; reportTaskID = task.id
        } catch { if validConnection { self.error = error.localizedDescription } }
    }

    private func submit() async {
        guard let plan, let receivedAt, canSubmit(at: Date()) else { return }
        submitting = true; defer { submitting = false }
        let accepted = await store.submitAssessment(plan, recipe: context.recipe, baselineTaskID: baselineID, controller: context.controller, receivedAt: receivedAt, connectionGeneration: context.session, identity: context.identity)
        if accepted { dismiss() } else { error = store.submissionNotice }
    }
}

struct AssessmentResultView: View {
    let result: RecipeAssessmentResult
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(result.report.outcome == "blocked" ? "检查发现阻塞项" : "检查已完成 · 配方仍需验证").font(.headline)
            TimelineView(.periodic(from: .now, by: 1)) { timeline in
                Text("规则 \(result.report.rulesVersion)" + (result.report.rulesVersion < 2 ? " · 历史规则记录" : "") + " · " + (result.isExpired(now: timeline.date) ? "证据已过期" : "证据快照")).font(.caption).foregroundStyle(.secondary)
            }
            Text("复核起点 " + Date(timeIntervalSince1970: result.checkedAt).formatted(date: .abbreviated, time: .standard) + " · 有效至 " + Date(timeIntervalSince1970: result.expiresAt).formatted(date: .omitted, time: .standard)).font(.caption).foregroundStyle(.secondary)
            ForEach(result.runtimes.keys.sorted(), id: \.self) { node in
                VStack(alignment: .leading, spacing: 8) {
                    Text(node).font(.headline)
                    Text("文件声明：vLLM " + (result.declaredVersion(node: node, package: "vllm") ?? "未确认") + " · PyTorch " + (result.declaredVersion(node: node, package: "torch") ?? "未确认") + " · CUDA " + (result.declaredVersion(node: node, package: "torch", field: "cuda") ?? "未确认")).font(.caption).foregroundStyle(.secondary)
                    ForEach(result.report.checks.filter { $0.node == node }) { check in checkRow(check) }
                }
            }
            ForEach(result.report.checks.filter { $0.node == nil }) { check in checkRow(check) }
        }.frame(maxWidth: .infinity, alignment: .leading)
    }
    private func checkRow(_ check: RecipeAssessmentReport.Check) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack {
                Text(check.title).font(.subheadline.bold())
                Spacer()
                Text(check.status == "passed" ? "声明条件满足" : check.status == "blocked" ? "存在阻塞" : "待确认").font(.caption).foregroundStyle(check.status == "blocked" ? Color.orange : Color.secondary)
            }
            Text(check.detail).font(.caption).foregroundStyle(.secondary)
        }
    }
}
