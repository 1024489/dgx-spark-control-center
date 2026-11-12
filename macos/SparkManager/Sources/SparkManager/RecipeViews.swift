import SwiftUI
import SparkCore

private typealias RecipeViewState<Value> = SwiftUI.State<Value>
private enum RecipeSheet: Identifiable {
    case editor(RecipeEditorContext)
    case action(RecipeActionContext)
    case weights(WeightCheckContext)
    case assessment(AssessmentContext)
    case runtime(AssessmentContext)
    case model(AssessmentContext)
    var id: UUID { switch self { case .editor(let value): value.id; case .action(let value): value.id; case .weights(let value): value.id; case .assessment(let value): value.id; case .runtime(let value): value.id; case .model(let value): value.id } }
}

struct ModelRecipesView: View {
    @EnvironmentObject var store: AppStore
    @RecipeViewState private var sheet: RecipeSheet?
    @RecipeViewState private var notice: String?

    private var canEdit: Bool {
        store.capabilities?.authorRecipes == true && store.pendingSubmission == nil && !store.submissionInFlight && store.submissionStorageError == nil
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text("模型部署配方").font(.title2.bold())
                Spacer()
                Button("新建草稿") { openEditor(nil) }.accessibilityLabel("新建模型配方草稿").disabled(!canEdit || store.serviceCatalog == nil)
                Button("刷新配方") { Task { await store.refreshRecipes() } }
                    .accessibilityLabel("刷新模型配方")
                    .disabled(store.recipesRefreshing || store.capabilities?.modelRecipes != true)
            }
            if store.capabilities?.modelRecipes == true {
                Text("配方保留模型来源和逐台参数。草稿还需完成权重与部署验证，保存草稿不会改变设备运行。").foregroundStyle(.secondary)
                if store.recipesRefreshing { ProgressView("正在读取配方…") }
                if let notice { Text(notice).foregroundStyle(.orange) }
                if let error = store.recipesError { Text("本次配方读取未完成：" + error).foregroundStyle(.orange) }
                if let received = store.recipesReceivedAt {
                    Text("上次读取 " + received.formatted(date: .abbreviated, time: .standard)).font(.caption).foregroundStyle(.secondary)
                    if store.recipes.isEmpty { Text("尚无未归档配方。").foregroundStyle(.secondary) }
                    ForEach(store.recipes.filter { store.matchesSearch(.recipe, objectId: $0.id) }) { recipe in recipeCard(recipe) }
                } else if !store.recipesRefreshing && store.recipesError == nil {
                    Text("尚无配方读取记录。").foregroundStyle(.secondary)
                }
            } else {
                Text("管理组件尚未提供配方查询能力。").foregroundStyle(.secondary)
            }
        }.task(id: store.capabilities?.modelRecipes) { await store.refreshRecipes() }
        .sheet(item: $sheet) { item in
            switch item {
            case .editor(let context): RecipeEditorView(context: context)
            case .action(let context): RecipeActionView(context: context)
            case .weights(let context): WeightCheckView(context: context)
            case .assessment(let context): RecipeAssessmentView(context: context)
            case .runtime(let context): RecipeRuntimeView(context: context)
            case .model(let context): ModelValidationHistoryView(context: context)
            }
        }
    }

    private func recipeCard(_ recipe: ModelRecipe) -> some View {
        VStack(alignment: .leading, spacing: 9) {
            HStack {
                Text(recipe.name).font(.headline)
                Text("修订 \(recipe.revision)").foregroundStyle(.secondary)
                Spacer()
                Text(recipe.status == "draft" ? "草稿" : "状态待核对").font(.caption)
            }
            if !recipe.description.isEmpty { Text(recipe.description).foregroundStyle(.secondary) }
            Text("来源修订 \(recipe.sourceRevision) · 登记目录修订 \(recipe.source.registryRevision)").font(.caption).foregroundStyle(.secondary)
            if recipe.protected { Label("受保护服务", systemImage: "lock.shield").font(.caption) }
            ForEach(recipe.parameters.keys.sorted(), id: \.self) { node in
                VStack(alignment: .leading, spacing: 3) {
                    Text(store.serviceCatalog?.nodes[node]?.label ?? node).font(.subheadline.bold())
                    if let model = scalar(recipe.parameters[node]?["model"]) { Text(model).font(.caption).foregroundStyle(.secondary) }
                    Text("上下文 " + (scalar(recipe.parameters[node]?["max_model_len"]) ?? "未知") + " · 引擎内存比例 " + (scalar(recipe.parameters[node]?["gpu_memory_utilization"]) ?? "未知"))
                        .font(.caption)
                }
            }
            Text("来源核对 " + Date(timeIntervalSince1970: recipe.sourceConfirmedAt).formatted(date: .abbreviated, time: .standard)).font(.caption).foregroundStyle(.secondary)
            if recipe.requiresValidation { Text("配方尚未完成部署验证。").font(.caption).foregroundStyle(.orange) }
            HStack {
                Button("编辑草稿") { openEditor(recipe) }.accessibilityLabel("编辑草稿：" + recipe.name)
                Button("复制") { openAction(.recipeClone, recipe) }.accessibilityLabel("复制配方：" + recipe.name)
                Button("归档") { openAction(.recipeArchive, recipe) }.accessibilityLabel("归档配方：" + recipe.name)
            }.disabled(!canEdit)
            Button("文件校验与基线") {
                do { sheet = .weights(WeightCheckContext(recipe: recipe, controller: try store.management().node, session: store.controlGeneration)) }
                catch { notice = error.localizedDescription }
            }.accessibilityLabel("文件校验与基线：" + recipe.name).disabled(store.capabilities?.verifyModelFiles == nil)
            Button("平台检查与历史") {
                do {
                    guard let identity = store.capabilities?.identity else { throw ValidationError("尚未取得管理身份") }
                    sheet = .assessment(AssessmentContext(recipe: recipe, controller: try store.management().node, session: store.controlGeneration, identity: identity))
                } catch { notice = error.localizedDescription }
            }.accessibilityLabel("平台检查与历史：" + recipe.name).disabled(store.capabilities?.modelAssessments != true)
            Button("运行时验证与报告") {
                do {
                    guard let identity = store.capabilities?.identity else { throw ValidationError("尚未取得管理身份") }
                    sheet = .runtime(AssessmentContext(recipe: recipe, controller: try store.management().node, session: store.controlGeneration, identity: identity))
                } catch { notice = error.localizedDescription }
            }.accessibilityLabel("运行时验证与报告：" + recipe.name).disabled(store.capabilities?.runtimeVerifications != true)
            Button("GPU验证记录") {
                do {
                    guard let identity = store.capabilities?.identity else { throw ValidationError("尚未取得管理身份") }
                    sheet = .model(AssessmentContext(recipe: recipe, controller: try store.management().node, session: store.controlGeneration, identity: identity))
                } catch { notice = error.localizedDescription }
            }.accessibilityLabel("GPU验证记录：" + recipe.name).disabled(store.capabilities?.modelVerifications != true)
        }.padding(14).overlay(RoundedRectangle(cornerRadius: 10).stroke(.quaternary))
    }

    private func openEditor(_ recipe: ModelRecipe?) {
        do {
            guard let catalog = store.serviceCatalog else { throw ValidationError("请先刷新服务目录") }
            sheet = .editor(RecipeEditorContext(editing: recipe, controller: try store.management().node, catalog: catalog, session: store.controlGeneration))
        } catch { notice = error.localizedDescription }
    }

    private func openAction(_ action: ManagedOperation, _ recipe: ModelRecipe) {
        do { sheet = .action(RecipeActionContext(action: action, recipe: recipe, controller: try store.management().node, session: store.controlGeneration)) }
        catch { notice = error.localizedDescription }
    }

    private func scalar(_ value: RPCValue?) -> String? {
        switch value {
        case let .string(value): return value
        case let .int(value): return String(value)
        case let .number(value): return String(value)
        default: return nil
        }
    }
}
