import SwiftUI
import SparkCore

private typealias SearchViewState<Value> = SwiftUI.State<Value>

extension SearchDocument {
    var destination: AppPage? {
        switch kind {
        case .page: return AppPage(rawValue: objectId)
        case .device: return .resources
        case .service: return .services
        case .asset, .recipe: return .models
        case .mode: return .modes
        case .task: return .tasks
        }
    }
}

struct GlobalSearchView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    @SearchViewState private var query = ""
    @SearchViewState private var selection: String?
    @SearchViewState private var loading = false
    @SearchViewState private var requestToken = UUID()
    @SearchViewState private var notice: String?
    @FocusState private var queryFocused: Bool
    private var result: SearchResponse { GlobalSearch.search(query, documents: store.searchDocuments()) }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("全局搜索").font(.title2.bold()).accessibilityAddTraits(.isHeader)
            TextField("名称、模型、服务、模式或任务编号", text: $query)
                .textFieldStyle(.roundedBorder).focused($queryFocused)
                .onSubmit { choose() }
                .onKeyPress(.downArrow) { move(1); return .handled }
                .onKeyPress(.upArrow) { move(-1); return .handled }
                .accessibilityLabel("搜索名称或编号")
            Text("搜索已加载的页面、设备、服务、模型资产、配方、模式与任务；选择结果定位原对象，不执行设备操作。").font(.caption).foregroundStyle(.secondary)
            if loading { ProgressView("正在刷新可读取的目录…").controlSize(.small) }
            if store.capabilities == nil { Text("管理服务未连接，远端结果可能缺失或来自上次读取。").font(.caption).foregroundStyle(.orange) }
            if store.controlError != nil || store.inventoryError != nil || store.recipesError != nil {
                Text("部分来源读取未完成，结果仅覆盖已加载对象；未命中不代表远端对象不存在。").font(.caption).foregroundStyle(.orange)
            }
            if let notice = result.notice { Text(notice).foregroundStyle(.orange) }
            if let notice { Text(notice).foregroundStyle(.orange) }
            let values = result.items, generation = store.controlGeneration
            List(selection: $selection) {
                ForEach(values) { item in
                    VStack(alignment: .leading, spacing: 4) {
                        HStack { Text(item.title).font(.headline).lineLimit(1); Spacer(); Text(item.kind.title).font(.caption).foregroundStyle(.secondary) }
                        Text(item.subtitle).font(.caption).foregroundStyle(.secondary).lineLimit(2)
                    }.padding(.vertical, 4).tag(item.id).contentShape(Rectangle())
                        .onTapGesture(count: 2) { choose(item, generation: generation) }
                }
            }.overlay {
                if values.isEmpty && result.notice == nil { Text("已加载对象中没有匹配结果").foregroundStyle(.secondary) }
            }
            Text("匹配\(result.total)项" + (result.hasMore ? "，显示前50项；请补充关键词缩小范围。" : "")).font(.caption).foregroundStyle(.secondary)
            HStack {
                Button("刷新目录") { Task { await refresh() } }.disabled(loading)
                Spacer()
                Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("打开所选") { choose() }.disabled(values.isEmpty).keyboardShortcut(.defaultAction)
            }
        }.padding(22).frame(width: 720, height: 540)
        .onAppear { queryFocused = true; selection = result.items.first?.id }
        .onChange(of: result.items.map(\.id)) { _, ids in if !ids.contains(selection ?? "") { selection = ids.first } }
        .onChange(of: query) { _, _ in selection = result.items.first?.id; notice = nil }
        .task(id: store.controlGeneration) { await refresh() }
        .onDisappear { requestToken = UUID(); loading = false }
    }

    private func move(_ offset: Int) {
        let ids = result.items.map(\.id)
        guard !ids.isEmpty else { return }
        let current = ids.firstIndex(of: selection ?? "") ?? (offset > 0 ? -1 : ids.count)
        selection = ids[min(ids.count-1,max(0,current+offset))]
    }
    private func choose(_ document: SearchDocument? = nil, generation: UUID? = nil) {
        let values = result.items
        guard let item = document ?? values.first(where: { $0.id == selection }) ?? values.first else { return }
        if !store.chooseSearchResult(item, generation: generation ?? store.controlGeneration) { notice = "对象或连接已变化，请刷新目录后再选择。" }
    }
    @MainActor private func refresh() async {
        let token = UUID(); requestToken = token; loading = true; notice = nil
        defer { if requestToken == token { loading = false } }
        await store.refreshSearchData()
    }
}
