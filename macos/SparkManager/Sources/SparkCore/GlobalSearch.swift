import Foundation

public enum SearchKind: String, Codable, CaseIterable {
    case page, device, service, asset, recipe, mode, task
    public var title: String {
        switch self {
        case .page: return "页面"
        case .device: return "设备"
        case .service: return "服务"
        case .asset: return "模型资产"
        case .recipe: return "部署配方"
        case .mode: return "运行模式"
        case .task: return "任务"
        }
    }
}

public struct SearchDocument: Codable, Hashable, Identifiable {
    public let kind: SearchKind
    public let objectId: String
    public let parentId: String?
    public let title: String
    public let subtitle: String
    public let keywords: [String]
    public var id: String { kind.rawValue + ":\(parentId?.utf8.count ?? 0):" + (parentId ?? "") + ":" + objectId }
    public init(kind: SearchKind, objectId: String, parentId: String? = nil, title: String, subtitle: String, keywords: [String] = []) {
        self.kind = kind; self.objectId = objectId; self.parentId = parentId; self.title = title; self.subtitle = subtitle; self.keywords = keywords
    }
}

public struct SearchResponse {
    public let items: [SearchDocument]
    public let total: Int
    public let notice: String?
    public var hasMore: Bool { total > items.count }
}

public enum GlobalSearch {
    private static func normalized(_ text: String) -> String {
        text.precomposedStringWithCanonicalMapping.folding(options: [.caseInsensitive,.diacriticInsensitive,.widthInsensitive], locale: Locale(identifier: "en_US_POSIX"))
    }
    public static func search(_ query: String, documents: [SearchDocument]) -> SearchResponse {
        guard query.count <= 200 else { return SearchResponse(items: [], total: 0, notice: "关键词最多200字") }
        let terms = normalized(query).split(whereSeparator: \.isWhitespace).map(String.init)
        guard terms.count <= 8 else { return SearchResponse(items: [], total: 0, notice: "最多同时输入8个关键词") }
        let phrase = terms.joined(separator: " ")
        var seen = Set<String>(), ranked: [(document: SearchDocument, score: Int)] = []
        for document in documents where seen.insert(document.id).inserted {
            if terms.isEmpty {
                if document.kind == .page { ranked.append((document,0)) }
                continue
            }
            let title = normalized(document.title)
            let text = normalized(([document.title,document.subtitle,document.objectId,document.parentId ?? ""]+document.keywords).joined(separator: " "))
            guard terms.allSatisfy(text.contains) else { continue }
            let score = normalized(document.objectId) == phrase ? 1_200 : title == phrase ? 1_000 : title.hasPrefix(phrase) ? 800 : title.contains(phrase) ? 600 : 200
            ranked.append((document,score+terms.filter(title.contains).count*10))
        }
        ranked.sort {
            if $0.score != $1.score { return $0.score > $1.score }
            let leftKind = SearchKind.allCases.firstIndex(of: $0.document.kind)!, rightKind = SearchKind.allCases.firstIndex(of: $1.document.kind)!
            if leftKind != rightKind { return leftKind < rightKind }
            let left = normalized($0.document.title), right = normalized($1.document.title)
            return left == right ? $0.document.id < $1.document.id : left < right
        }
        return SearchResponse(items: Array(ranked.prefix(50)).map(\.document), total: ranked.count, notice: nil)
    }
}

public enum TaskStatusText {
    public static func label(_ value: String) -> String {
        ["paused":"已暂停","queued":"等待执行","checking":"检查条件","waiting_drain":"等待排空","running":"正在执行","verifying":"验证结果","succeeded":"已完成","failed":"失败","cancelled":"已取消","rolling_back":"恢复中","rolled_back":"已恢复","needs_attention":"需要核查"][value] ?? value
    }
}

public enum GlobalSearchCatalog {
    public static func documents(config: ConnectionConfig, catalog: ServiceCatalog?, inventory: ModelInventorySnapshot?, recipes: [ModelRecipe], modes: [ModeRevision], tasks: [ManagedTask], pages: [SearchDocument] = []) -> [SearchDocument] {
        var result = pages
        for node in config.nodes {
            result.append(SearchDocument(kind: .device, objectId: node.id, title: node.label, subtitle: "\(node.user)@\(node.host):\(node.sshPort)", keywords: [node.group ?? "",node.sshAlias]+node.probes.map(\.name)))
        }
        if let catalog {
            for id in catalog.services.keys.sorted() {
                guard let service = catalog.services[id] else { continue }
                let nodes = service.members.keys.sorted().map { catalog.nodes[$0]?.label ?? $0 }
                result.append(SearchDocument(kind: .service, objectId: id, title: service.label, subtitle: nodes.joined(separator: "、"), keywords: [service.state,service.driver ?? ""]+service.dependsOn))
            }
        }
        if let inventory {
            for id in inventory.nodes.keys.sorted() {
                for name in (inventory.nodes[id]?.assets ?? [:]).keys.sorted() {
                    guard let asset = inventory.nodes[id]?.assets?[name] else { continue }
                    let label = catalog?.nodes[id]?.label ?? config.nodes.first(where: { $0.id == id })?.label ?? id
                    result.append(SearchDocument(kind: .asset, objectId: name, parentId: id, title: asset.modelIdentifier ?? name, subtitle: label+" · "+name+" · "+asset.state, keywords: [asset.imageRef ?? "",asset.registration]))
                }
            }
        }
        for recipe in recipes {
            result.append(SearchDocument(kind: .recipe, objectId: recipe.id, title: recipe.name, subtitle: recipe.serviceId+" · 修订\(recipe.revision)", keywords: [recipe.description,recipe.status,recipe.status == "draft" ? "草稿 待验证" : "",recipe.sourceId]))
        }
        for mode in modes {
            result.append(SearchDocument(kind: .mode, objectId: mode.id, title: mode.name, subtitle: "修订\(mode.revision)", keywords: [mode.description]+mode.scope+mode.desired.keys.sorted()))
        }
        for task in tasks {
            result.append(SearchDocument(kind: .task, objectId: task.id, title: task.displayName, subtitle: TaskStatusText.label(task.status)+" · "+task.id, keywords: [task.action,task.status,task.status == "needs_attention" ? "待核查" : ""]))
        }
        return result
    }
}
