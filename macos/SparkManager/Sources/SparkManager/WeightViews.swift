import SwiftUI
import SparkCore

private typealias WeightViewState<Value> = SwiftUI.State<Value>

struct WeightCheckContext: Identifiable {
    let id = UUID()
    let recipe: ModelRecipe
    let controller: NodeConnection
    let session: UUID
}

struct WeightCheckView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let context: WeightCheckContext
    @WeightViewState private var baselines: [WeightBaselineSummary] = []
    @WeightViewState private var baselinesLoaded = false
    @WeightViewState private var baselineID = ""
    @WeightViewState private var plan: WeightCheckPlan?
    @WeightViewState private var receivedAt: Date?
    @WeightViewState private var loading = false
    @WeightViewState private var submitting = false
    @WeightViewState private var error: String?

    private var validConnection: Bool {
        context.session == store.controlGeneration && (try? store.management().node) == context.controller
    }
    private var canSubmit: Bool {
        validConnection && baselinesLoaded && !loading && !submitting && store.capabilities?.verifyModelFiles == true &&
        store.capabilities?.role == "admin" && store.pendingSubmission == nil && store.submissionStorageError == nil && !store.submissionInFlight &&
        receivedAt.map { (0...120).contains(Date().timeIntervalSince($0)) } == true &&
        plan?.catalogRevision == store.serviceCatalog?.registryRevision && plan != nil && plan?.baselineTaskId == (baselineID.isEmpty ? nil : baselineID)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("校验模型文件").font(.title2.bold())
            Text(context.recipe.name + " · 配方修订 \(context.recipe.revision)").font(.headline)
            Text("完整读取已登记权重文件并计算内容摘要，不加载或替换模型。读取会占用磁盘带宽，取消在当前文件读取结束后生效。").foregroundStyle(.secondary)
            HStack {
                Button("刷新可用基线") { Task { await loadBaselines() } }.disabled(loading || submitting || !validConnection)
                if loading { ProgressView().controlSize(.small) }
            }
            if baselinesLoaded {
                Picker("校验方式", selection: $baselineID) {
                    Text("建立新的本地基线").tag("")
                    ForEach(baselines) { baseline in
                        Text("对比 " + Date(timeIntervalSince1970: baseline.completedAt).formatted(date: .abbreviated, time: .standard) + " · " + String(baseline.taskId.prefix(8))).tag(baseline.taskId)
                    }
                }.disabled(loading || submitting)
                if baselines.isEmpty { Text("此来源尚无完整基线，首次校验将建立本地记录。").font(.caption).foregroundStyle(.secondary) }
                Button("检查文件清单") { Task { await loadPlan() } }.disabled(loading || submitting || !validConnection)
            }
            ScrollView {
                if let plan {
                    VStack(alignment: .leading, spacing: 14) {
                        Text("完整读取 \(plan.fileCount) 个文件 · " + bytes(plan.totalBytes)).font(.headline)
                        ForEach(plan.nodes.keys.sorted(), id: \.self) { node in
                            if let member = plan.nodes[node] {
                                VStack(alignment: .leading, spacing: 6) {
                                    Text(store.serviceCatalog?.nodes[node]?.label ?? node).font(.headline)
                                    Text(bytes(member.manifest.totalBytes) + " · \(member.manifest.files.count) 个文件").font(.caption).foregroundStyle(.secondary)
                                    if member.manifest.index != nil { Text("包含分片索引身份及内容摘要核对").font(.caption).foregroundStyle(.secondary) }
                                    ForEach(member.manifest.files) { file in
                                        HStack { Text(file.name).lineLimit(2); Spacer(); Text(bytes(file.size)).monospacedDigit() }.font(.caption)
                                    }
                                }
                            }
                        }
                        Text("\(plan.mode == "capture" ? "首次本地基线" : "指定本地基线对比")；不证明官方来源真实性或部署兼容性。").font(.caption).foregroundStyle(.secondary)
                    }.frame(maxWidth: .infinity, alignment: .leading)
                } else { Text("检查文件清单后，核对参与设备和完整读取量，再确认提交。").foregroundStyle(.secondary) }
            }.frame(minHeight: 160, maxHeight: 330)
            if !validConnection { Text("管理连接已变化，请关闭后重新打开。").foregroundStyle(.orange) }
            if let plan, plan.catalogRevision != store.serviceCatalog?.registryRevision { Text("登记目录已变化，请重新检查文件清单。").foregroundStyle(.orange) }
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            HStack {
                Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction).disabled(submitting)
                Spacer()
                if submitting { ProgressView().controlSize(.small) }
                Button(baselineID.isEmpty ? "确认建立本地基线" : "确认完整读取并对比") { Task { await submit() } }
                    .buttonStyle(.borderedProminent).disabled(!canSubmit)
            }
        }.padding(24).frame(width: 700)
        .task { await loadBaselines() }
        .onChange(of: baselineID) { _, _ in plan = nil; receivedAt = nil; error = nil }
    }

    private func bytes(_ value: Int) -> String { ByteCountFormatter.string(fromByteCount: Int64(value), countStyle: .file) }

    private func loadBaselines() async {
        guard validConnection, !loading else { return }
        loading = true; defer { loading = false }
        baselinesLoaded = false; plan = nil; receivedAt = nil; error = nil
        do {
            let values: [WeightBaselineSummary] = try await ManagementClient(node: context.controller).call("models.weights.baselines", ["recipe_id": .string(context.recipe.id), "revision": .int(context.recipe.revision)])
            guard validConnection else { throw ValidationError("读取期间管理连接变化") }
            for value in values { try value.validate(recipe: context.recipe) }
            guard Set(values.map(\.taskId)).count == values.count else { throw ValidationError("基线列表包含重复记录") }
            baselines = values; baselineID = values.first?.taskId ?? ""; baselinesLoaded = true
        } catch { self.error = "完整基线读取未完成：" + error.localizedDescription }
    }

    private func loadPlan() async {
        guard validConnection, baselinesLoaded, !loading else { return }
        let selected = baselineID
        loading = true; defer { loading = false }
        plan = nil; receivedAt = nil; error = nil
        do {
            if !selected.isEmpty {
                guard let baseline = baselines.first(where: { $0.taskId == selected }) else { throw ValidationError("所选基线不在当前清单") }
                try baseline.validate(recipe: context.recipe)
            }
            var params: [String: RPCValue] = ["recipe_id": .string(context.recipe.id), "revision": .int(context.recipe.revision)]
            if !selected.isEmpty { params["baseline_task_id"] = .string(selected) }
            let value: WeightCheckPlan = try await ManagementClient(node: context.controller).call("models.weights.preview", params)
            guard validConnection, selected == baselineID else { throw ValidationError("读取期间连接或基线选择变化") }
            try value.validate(recipe: context.recipe, catalogRevision: store.serviceCatalog?.registryRevision, baselineTaskID: selected.isEmpty ? nil : selected)
            plan = value; receivedAt = Date()
        } catch { self.error = error.localizedDescription }
    }

    private func submit() async {
        guard let plan, let receivedAt, canSubmit else { return }
        submitting = true; defer { submitting = false }
        let accepted = await store.submitWeightCheck(plan, recipe: context.recipe, baselineTaskID: baselineID.isEmpty ? nil : baselineID, controller: context.controller, receivedAt: receivedAt, connectionGeneration: context.session)
        if accepted { dismiss() } else { error = store.submissionNotice }
    }
}

struct WeightResultView: View {
    let result: WeightCheckResult
    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(result.mode == "capture" ? "完整本地基线已记录" : result.matchesBaseline == true ? "与指定本地基线一致" : "与指定本地基线不一致").font(.headline)
            Text("\(result.fileCount) 个完整文件 · " + ByteCountFormatter.string(fromByteCount: Int64(result.totalBytes), countStyle: .file)).font(.subheadline)
            Text("内容摘要用于本地对比；模型来源和部署条件仍需验证。").font(.caption).foregroundStyle(.secondary)
            ForEach(result.nodes.keys.sorted(), id: \.self) { node in
                DisclosureGroup(node + " · 文件内容摘要") {
                    ForEach(result.nodes[node] ?? [], id: \.fileIndex) { record in
                        VStack(alignment: .leading, spacing: 3) {
                            Text(record.file.name).font(.caption.bold())
                            Text(record.sha256).font(.caption.monospaced()).textSelection(.enabled)
                        }.frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
            }
        }
    }
}
