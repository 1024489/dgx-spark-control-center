import Foundation
import SparkCore

func globalSearchChecks(catalog: ServiceCatalog, inventory: ModelInventorySnapshot, recipe: ModelRecipe, mode: ModeRevision) throws {
    let page = SearchDocument(kind: .page, objectId: "模型资产", title: "模型资产", subtitle: "打开页面")
    let model = SearchDocument(kind: .asset, objectId: "model-one", parentId: "head", title: "Qwen 千问 8B", subtitle: "Spark-1", keywords: ["Spark-1"])
    let service = SearchDocument(kind: .service, objectId: "head.qwen", title: "问答服务", subtitle: "Qwen Spark-1")
    let exactID = SearchDocument(kind: .task, objectId: "qwen", title: "其他任务", subtitle: "")
    let documents = [model,service,exactID,page,model]
    let folded = GlobalSearch.search("ＱＷＥＮ", documents: documents)
    expect(folded.total == 3 && folded.items.first?.id == exactID.id, "全角大小写归一化且精确对象编号优先")
    let terms = GlobalSearch.search("spark-1 千问", documents: documents)
    expect(terms.items.map(\.id) == [model.id], "多个关键词须同时在同一对象匹配")
    expect(GlobalSearch.search("qwen spark-2", documents: documents).items.isEmpty, "不能拼接不同对象的关键词误命中")
    expect(GlobalSearch.search("  ", documents: documents).items.map(\.id) == [page.id], "空查询仅展示页面入口而不把全部业务对象摊开")
    let sibling = SearchDocument(kind: .asset, objectId: model.objectId, parentId: "worker", title: model.title, subtitle: "Spark-2")
    expect(sibling.id != model.id && GlobalSearch.search("千问", documents: [model,sibling]).total == 2, "不同节点同名资产拥有独立目标")
    let many = (0..<60).map { SearchDocument(kind: .device, objectId: "n\($0)", title: "设备 \($0)", subtitle: "") }
    let capped = GlobalSearch.search("设备", documents: many)
    expect(capped.total == 60 && capped.items.count == 50 && capped.hasMore, "结果有显示上限且保留实际匹配总数")
    expect(GlobalSearch.search("设备", documents: Array(many.reversed())).items.map(\.id) == capped.items.map(\.id), "搜索排序稳定，不依赖来源字典顺序")
    expect(GlobalSearch.search(String(repeating: "词", count: 201), documents: documents).notice != nil, "过长查询有明确提示而不静默截断")
    expect(GlobalSearch.search("a b c d e f g h i", documents: documents).notice != nil, "过多关键词明确拒绝而不丢掉部分条件")

    var device = node(); device.identityFile = "/tmp/unindexed-credential-marker"; device.group = "生产设备"
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    let task = try decoder.decode(ManagedTask.self, from: Data(#"{"id":"search-task","actor":"uid:test","action":"verify_recipe_model","status":"needs_attention","created_at":100,"payload":{"prompt":"unindexed-prompt-marker"}}"#.utf8))
    var raw = try JSONSerialization.jsonObject(with: JSONEncoder().encode(inventory)) as! [String: Any]
    var nodes = raw["nodes"] as! [String: Any], head = nodes["head"] as! [String: Any]
    var assets = head["assets"] as! [String: Any], asset = assets["model-one"] as! [String: Any]
    var parameters = asset["parameters"] as! [String: Any]; parameters["api_key"] = "unindexed-token-marker"
    asset["parameters"] = parameters; assets["model-one"] = asset; head["assets"] = assets; nodes["head"] = head; raw["nodes"] = nodes
    let sensitiveInventory = try decoder.decode(ModelInventorySnapshot.self, from: JSONSerialization.data(withJSONObject: raw))
    let corpus = GlobalSearchCatalog.documents(config: ConnectionConfig(nodes: [device]), catalog: catalog, inventory: sensitiveInventory, recipes: [recipe], modes: [mode], tasks: [task], pages: [page])
    expect(Set(corpus.map(\.kind)) == Set(SearchKind.allCases), "真实类型目录覆盖页面设备服务资产配方模式和任务")
    expect(GlobalSearch.search("search-task", documents: corpus).items.first?.objectId == task.id, "任务编号可以精确定位原任务")
    expect(GlobalSearch.search("待核查", documents: corpus).items.contains(where: { $0.kind == .task }), "中文任务状态可检索")
    expect(GlobalSearch.search("生产设备", documents: corpus).items.contains(where: { $0.kind == .device }), "分组作为设备检索元数据")
    expect(GlobalSearch.search("org/Model", documents: corpus).items.contains(where: { $0.kind == .asset && $0.parentId == "head" && $0.objectId == "model-one" }), "模型标识命中具体节点的具体资产")
    for marker in ["unindexed-credential-marker","unindexed-prompt-marker","unindexed-token-marker"] {
        expect(GlobalSearch.search(marker, documents: corpus).items.isEmpty, "不索引密钥引用任意参数或任务正文："+marker)
    }
}
