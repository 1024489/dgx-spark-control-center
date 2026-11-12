import SwiftUI
import SparkCore

private typealias RecipeEditState<Value> = SwiftUI.State<Value>

struct RecipeEditorContext: Identifiable {
    let id = UUID()
    let editing: ModelRecipe?
    let controller: NodeConnection
    let catalog: ServiceCatalog
    let session: UUID
}

struct RecipeEditorView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let context: RecipeEditorContext
    @RecipeEditState private var name = ""
    @RecipeEditState private var detail = ""
    @RecipeEditState private var selectedService = ""
    @RecipeEditState private var source: ModelSourceSnapshot?
    @RecipeEditState private var receivedAt: Date?
    @RecipeEditState private var contexts: [String: String] = [:]
    @RecipeEditState private var fractions: [String: String] = [:]
    @RecipeEditState private var backend = ""
    @RecipeEditState private var loading = false
    @RecipeEditState private var saving = false
    @RecipeEditState private var error: String?
    @RecipeEditState private var originalOverridesCleared = false

    private var catalog: ServiceCatalog { store.serviceCatalog ?? context.catalog }
    private var services: [String] { catalog.services.keys.filter { catalog.services[$0]?.driver == "legacy_engine" }.sorted() }
    private var availableBackends: [String] {
        ["uni", "mp", "ray"].filter { store.capabilities?.recipeExecutionBackends?.contains($0) == true && (source?.members.count == 1 || $0 == "ray") }
    }
    private var canSave: Bool {
        source?.serviceId == selectedService && receivedAt.map { (0...120).contains(Date().timeIntervalSince($0)) } == true &&
        source?.registryRevision == store.serviceCatalog?.registryRevision &&
        context.session == store.controlGeneration && store.capabilities?.authorRecipes == true &&
        store.pendingSubmission == nil && store.submissionStorageError == nil && !store.submissionInFlight && !loading && !saving &&
        (backend.isEmpty || availableBackends.contains(backend))
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text(context.editing == nil ? "新建模型配方草稿" : "编辑模型配方草稿").font(.title2.bold())
            Text("仅保存配置修订，不下载、启动或替换模型。").foregroundStyle(.secondary)
            TextField("配方名称", text: $name).textFieldStyle(.roundedBorder)
            TextField("说明", text: $detail).textFieldStyle(.roundedBorder)
            Picker("模型服务", selection: $selectedService) {
                Text("请选择已登记模型服务").tag("")
                ForEach(services, id: \.self) { id in Text(catalog.services[id]?.label ?? id).tag(id) }
            }.disabled(context.editing != nil || loading || saving)
            HStack {
                Button("核对当前模型来源") { Task { await loadSource() } }.disabled(loading || saving || selectedService.isEmpty || context.session != store.controlGeneration)
                if loading { ProgressView().controlSize(.small) }
                if let source { Text("登记目录修订 \(source.registryRevision)").font(.caption).foregroundStyle(.secondary) }
            }
            if source == nil, !originalOverridesCleared, let overrides = context.editing?.overrides, !overrides.isEmpty {
                VStack(alignment: .leading, spacing: 6) {
                    Text("原配方的覆盖参数尚待核对").font(.subheadline.bold())
                    ForEach(overrides.keys.sorted(), id: \.self) { node in
                        Text((context.catalog.nodes[node]?.label ?? node) + "：上下文 " + scalar(overrides[node]?["max_model_len"]) + "，内存比例 " + scalar(overrides[node]?["gpu_memory_utilization"]))
                            .font(.caption).foregroundStyle(.secondary)
                        if let value = overrides[node]?["distributed_executor_backend"] { Text("执行后端：" + scalar(value)).font(.caption).foregroundStyle(.secondary) }
                    }
                    Button("清除原配方的全部覆盖，重新核对来源") {
                        clearOverrides(); Task { await loadSource() }
                    }.disabled(loading || saving)
                    Text("此处仅修改当前表单；原配方修订保留。核对新来源后可重新填写目标参数。").font(.caption).foregroundStyle(.secondary)
                }
            }
            ScrollView {
                if let source {
                    VStack(alignment: .leading, spacing: 14) {
                        if source.protected {
                            Label("受保护来源，只能保留原参数", systemImage: "lock.shield").foregroundStyle(.secondary)
                        }
                        Picker("目标执行后端", selection: $backend) {
                            Text("沿用来源，不新增后端覆盖").tag("")
                            ForEach(availableBackends, id: \.self) { value in
                                Text(["uni": "单进程（uni）", "mp": "单机多进程（mp）", "ray": "Ray"][value] ?? value).tag(value)
                            }
                            if !backend.isEmpty, !availableBackends.contains(backend) { Text("原后端需重新选择：" + backend).tag(backend) }
                        }.disabled(source.protected || loading || saving || store.capabilities?.recipeExecutionBackends == nil)
                        if !backend.isEmpty, !availableBackends.contains(backend) {
                            Text("当前来源或管理服务不支持原目标后端；可升级服务或明确清除目标覆盖。").font(.caption).foregroundStyle(.orange)
                        }
                        if !backend.isEmpty || contexts.values.contains(where: { !$0.trimmingCharacters(in: .whitespaces).isEmpty }) || fractions.values.contains(where: { !$0.trimmingCharacters(in: .whitespaces).isEmpty }) || (!originalOverridesCleared && context.editing?.overrides?.values.contains(where: { !$0.isEmpty }) == true) {
                            Button("清除全部目标覆盖，重新核对来源") { clearOverrides(); Task { await loadSource() } }.disabled(loading || saving)
                        }
                        Text("执行后端用于确定目标配方的依赖条件；保存后仍需验证实际运行。").font(.caption).foregroundStyle(.secondary)
                        ForEach(source.members.keys.sorted(), id: \.self) { node in
                            VStack(alignment: .leading, spacing: 7) {
                                Text(catalog.nodes[node]?.label ?? node).font(.headline)
                                Text("当前部署：上下文 " + scalar(source.members[node]?.parameters["max_model_len"]) + "，引擎内存比例 " + scalar(source.members[node]?.parameters["gpu_memory_utilization"]))
                                    .font(.caption).foregroundStyle(.secondary)
                                TextField("目标上下文长度，留空沿用当前部署", text: binding($contexts, node)).textFieldStyle(.roundedBorder)
                                TextField("目标引擎内存比例（0到1），留空沿用", text: binding($fractions, node)).textFieldStyle(.roundedBorder)
                            }.disabled(source.protected || loading || saving)
                        }
                        Text("每台设备分别保留参数；保存后仍为待验证草稿。资源、权重与引擎条件需在部署前重新验证。").font(.caption).foregroundStyle(.secondary)
                    }
                } else { Text("先核对已登记服务的实际来源，再调整逐台参数。").foregroundStyle(.secondary) }
            }.frame(minHeight: 140, maxHeight: 330)
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            if context.session != store.controlGeneration { Text("管理连接已变化，请关闭后重新打开编辑。").foregroundStyle(.orange) }
            if let source, source.registryRevision != store.serviceCatalog?.registryRevision {
                Text("登记目录已变化；输入参数已保留，请重新核对当前模型来源。").foregroundStyle(.orange)
            }
            HStack {
                Button("取消") { dismiss() }.keyboardShortcut(.cancelAction).disabled(saving)
                Spacer()
                if saving { ProgressView().controlSize(.small) }
                Button("保存草稿修订") { Task { await save() } }.buttonStyle(.borderedProminent).disabled(!canSave)
            }
        }.padding(24).frame(width: 660)
        .onAppear {
            name = context.editing?.name ?? ""; detail = context.editing?.description ?? ""; selectedService = context.editing?.serviceId ?? ""
        }
        .onChange(of: selectedService) { _, _ in source = nil; receivedAt = nil; contexts = [:]; fractions = [:]; backend = ""; error = nil; originalOverridesCleared = false }
    }

    private func clearOverrides() { originalOverridesCleared = true; contexts = [:]; fractions = [:]; backend = ""; receivedAt = nil }

    private func binding(_ values: Binding<[String: String]>, _ node: String) -> Binding<String> {
        Binding(get: { values.wrappedValue[node] ?? "" }, set: { values.wrappedValue[node] = $0 })
    }

    private func scalar(_ value: RPCValue?) -> String {
        switch value { case .int(let value): return String(value); case .number(let value): return String(value); case .string(let value): return value; default: return "未知" }
    }

    private func loadSource() async {
        loading = true; defer { loading = false }
        let service = selectedService; let hadSource = source != nil
        do {
            guard let revision = store.serviceCatalog?.registryRevision, context.session == store.controlGeneration else { throw ValidationError("目录未知或连接已变化，请刷新后重新核对") }
            if let editing = context.editing, editing.overrides == nil { throw ValidationError("配方未提供显式覆盖参数，请刷新配方后重新编辑") }
            let value: ModelSourceSnapshot = try await ManagementClient(node: context.controller).call("models.source", ["service_id": .string(service), "catalog_revision": .int(revision)])
            guard service == selectedService, context.session == store.controlGeneration, store.serviceCatalog?.registryRevision == revision, value.serviceId == service, value.registryRevision == revision else {
                throw ValidationError("选择或连接已变化，请重新核对来源")
            }
            let overrides = originalOverridesCleared ? [:] : context.editing?.overrides ?? [:]
            let originalBackend = try RecipeDraft.editorBackend(original: overrides, source: value)
            let parameterNodes = hadSource ? Set(contexts.filter { !$0.value.trimmingCharacters(in: .whitespaces).isEmpty }.keys).union(fractions.filter { !$0.value.trimmingCharacters(in: .whitespaces).isEmpty }.keys) : Set(overrides.keys)
            guard parameterNodes.isSubset(of: Set(value.members.keys)) else { throw ValidationError("参与设备已变化，请明确核对并清除不再参与设备的覆盖参数，再重新核对来源") }
            if !hadSource {
                contexts = overrides.compactMapValues { value in value["max_model_len"].map { scalar($0) } }
                fractions = overrides.compactMapValues { value in value["gpu_memory_utilization"].map { scalar($0) } }
                backend = originalBackend
            }
            source = value; receivedAt = Date(); error = nil
        } catch { receivedAt = nil; self.error = error.localizedDescription }
    }

    private func save() async {
        guard let source, let receivedAt else { return }
        saving = true; defer { saving = false }
        do {
            let original = originalOverridesCleared ? [:] : context.editing?.overrides ?? [:]
            let overrides = try RecipeDraft.editorOverrides(source: source, original: original, contexts: contexts, fractions: fractions, backend: backend)
            let payload = try RecipeDraft(name: name, description: detail, overrides: overrides).payload(source: source, editing: context.editing)
            let accepted = await store.submitRecipeOperation(.recipeSave, payload: payload, controller: context.controller, receivedAt: receivedAt, connectionGeneration: context.session)
            if accepted { dismiss() } else { error = store.submissionNotice }
        } catch { self.error = error.localizedDescription }
    }
}

struct RecipeActionContext: Identifiable {
    let id = UUID()
    let action: ManagedOperation
    let recipe: ModelRecipe
    let controller: NodeConnection
    let session: UUID
    let receivedAt = Date()
}

struct RecipeActionView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let context: RecipeActionContext
    @RecipeEditState private var name = ""
    @RecipeEditState private var error: String?
    @RecipeEditState private var saving = false

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text(context.action.displayName).font(.title2.bold())
            Text(context.recipe.name + " · 修订 \(context.recipe.revision)").font(.headline)
            if context.action == .recipeClone {
                TextField("副本名称", text: $name).textFieldStyle(.roundedBorder)
                Text("复制保留该修订的来源、参数和保护条件，不部署模型。").foregroundStyle(.secondary)
            } else { Text("归档后从配方清单隐藏，历史修订和任务记录保留，不停止模型。").foregroundStyle(.secondary) }
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            HStack {
                Button("返回") { dismiss() }.disabled(saving)
                Spacer()
                if saving { ProgressView().controlSize(.small) }
                Button("确认" + (context.action == .recipeClone ? "复制" : "归档")) {
                    Task {
                        saving = true; defer { saving = false }
                        let payload: [String: RPCValue] = context.action == .recipeClone ?
                            ["recipe_id": .string(context.recipe.id), "revision": .int(context.recipe.revision), "name": .string(name)] :
                            ["recipe_id": .string(context.recipe.id), "expected_revision": .int(context.recipe.revision)]
                        let accepted = await store.submitRecipeOperation(context.action, payload: payload, controller: context.controller, receivedAt: context.receivedAt, connectionGeneration: context.session)
                        if accepted { dismiss() } else { error = store.submissionNotice }
                    }
                }.disabled(saving || store.submissionInFlight || store.pendingSubmission != nil || store.submissionStorageError != nil || context.session != store.controlGeneration || store.capabilities?.authorRecipes != true)
            }
        }.padding(24).frame(width: 560)
        .onAppear { name = String(context.recipe.name.prefix(72)) + " 副本" }
    }
}
