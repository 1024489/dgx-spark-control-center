import SwiftUI
import SparkCore

struct ModelRecipesView: View {
    @EnvironmentObject var store: AppStore

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text("模型部署配方").font(.title2.bold())
                Spacer()
                Button("刷新配方") { Task { await store.refreshRecipes() } }
                    .disabled(store.recipesRefreshing || store.capabilities?.modelRecipes != true)
            }
            if store.capabilities?.modelRecipes == true {
                Text("配方保留模型来源和逐台参数。草稿还需完成权重与部署验证，保存草稿不会改变设备运行。").foregroundStyle(.secondary)
                if store.recipesRefreshing { ProgressView("正在读取配方…") }
                if let error = store.recipesError { Text("本次配方读取未完成：" + error).foregroundStyle(.orange) }
                if let received = store.recipesReceivedAt {
                    Text("上次读取 " + received.formatted(date: .abbreviated, time: .standard)).font(.caption).foregroundStyle(.secondary)
                    if store.recipes.isEmpty { Text("尚无未归档配方。").foregroundStyle(.secondary) }
                    ForEach(store.recipes) { recipe in recipeCard(recipe) }
                } else if !store.recipesRefreshing && store.recipesError == nil {
                    Text("尚无配方读取记录。").foregroundStyle(.secondary)
                }
            } else {
                Text("管理组件尚未提供配方查询能力。").foregroundStyle(.secondary)
            }
        }.task(id: store.capabilities?.modelRecipes) { await store.refreshRecipes() }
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
        }.padding(14).overlay(RoundedRectangle(cornerRadius: 10).stroke(.quaternary))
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
