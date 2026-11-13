import SwiftUI
import SparkCore

private typealias NodeStorageState<Value> = SwiftUI.State<Value>
private func nodeStorageSize(_ bytes: Int?) -> String { bytes.map { ByteCountFormatter.string(fromByteCount: Int64($0), countStyle: .file) } ?? "未知" }
private func nodeStorageStatus(_ state: String) -> String {
    ["available": "已读取登记范围", "partial": "仅取得部分数据", "unavailable": "未取得数据", "unsupported": "当前节点不支持", "not_configured": "尚未登记目录"][state] ?? "状态尚未识别"
}
private func nodeStorageKind(_ kind: String) -> String { ["model_weights": "模型权重目录", "node_logs": "节点日志目录", "node_caches": "节点缓存目录"][kind] ?? kind }
private func nodeStorageReason(_ reason: String) -> String {
    ["directory_overlap": "重复目录已跳过", "symlink_skipped": "符号链接已跳过", "nested_mount_skipped": "嵌套挂载已跳过", "depth_budget_exceeded": "目录层级超过本次统计上限", "directory_changed": "目录在统计时发生变化", "invalid_file_metadata": "部分文件元数据无效", "file_changed": "文件在统计时发生变化", "special_file_skipped": "特殊文件已跳过", "entry_unavailable": "部分条目无法读取", "root_identity_changed": "登记目录身份已变化", "root_unavailable": "登记目录无法读取", "time_budget_exceeded": "达到本次统计时间上限", "entry_budget_exceeded": "达到本次条目统计上限", "metadata_overflow": "容量超过支持范围"][reason] ?? "存在当前版本尚未识别的统计限制"
}
private func nodeStorageLimitation(_ limitation: String) -> String {
    ["metadata_is_not_atomic_snapshot": "文件统计不是同一时刻的原子快照。", "allocated_bytes_are_not_exclusive_reclaimable_bytes": "已分配空间不代表删除后可独占回收的空间。", "image_sizes_include_shared_layers": "镜像包含共享层，不能简单相加。", "category_totals_can_overlap": "分类之间可能重叠，分类容量不能直接相加。", "directory_and_docker_metrics_may_overlap": "登记目录和Docker统计也可能重叠。", "docker_build_cache_volumes_and_container_writable_layers_not_included": "尚未统计Docker构建缓存、数据卷和容器可写层。", "node_kind_unsupported": "此类节点尚不支持容量采集。"][limitation] ?? "存在当前版本尚未识别的覆盖限制，请核对组件兼容性。"
}

struct NodeStorageConsoleView: View {
    @EnvironmentObject var store: AppStore
    @NodeStorageState private var selected = ""
    @NodeStorageState private var catalog: ServiceCatalog?
    @NodeStorageState private var caps: ControllerCapabilities?
    @NodeStorageState private var report: NodeStorageReport?
    @NodeStorageState private var controller: NodeConnection?
    @NodeStorageState private var generation: UUID?
    @NodeStorageState private var loading = false
    @NodeStorageState private var error: String?
    @NodeStorageState private var imagePage = 0
    private var nodes: [String] { catalog?.nodes.keys.filter { catalog?.nodes[$0]?.role == "spark" }.sorted() ?? [] }
    private var current: Bool {
        generation == store.controlGeneration && controller == (try? store.management().node) && caps?.identity == store.capabilities?.identity && caps?.role == store.capabilities?.role && catalog?.registryRevision == store.serviceCatalog?.registryRevision && report?.nodeID == selected
    }
    var body: some View {
        GroupBox("节点资产容量") {
            VStack(alignment: .leading, spacing: 12) {
                Text("按设备读取已登记的权重、日志、缓存目录和Docker镜像空间；未登记或未取得的数据不按零计算。选择设备后点击读取。").font(.callout)
                Text("分类统计登记目录内的全部文件，可能包含配置或下载缓存，不等同于有效模型权重。目录交叉时不能直接相加。").font(.caption).foregroundStyle(.secondary)
                HStack {
                    Picker("容量设备", selection: Binding(get: { selected }, set: { selected = $0; report = nil; error = nil; imagePage = 0 })) {
                        if nodes.isEmpty { Text("尚无可选Spark设备").tag("") }
                        ForEach(nodes, id: \.self) { id in Text(catalog?.nodes[id]?.label ?? id).tag(id) }
                    }.frame(maxWidth: 320).disabled(loading || caps?.allowsNodeStorageRead != true)
                    Button("读取节点容量") { Task { await load() } }.disabled(loading)
                    if loading { ProgressView().controlSize(.small) }
                }
                if let error { Text("未取得本次节点容量：" + error).foregroundStyle(.orange).textSelection(.enabled) }
                if caps == nil {
                    Text("尚未取得节点容量能力，请核对管理连接后读取。").foregroundStyle(.secondary)
                } else if caps?.allowsNodeStorageRead != true {
                    Text(caps?.nodeStorage == true ? "节点私有目录和镜像信息仅向管理员开放。" : "当前协调组件未提供节点容量能力，尚未取得数据。").foregroundStyle(.secondary)
                } else if nodes.isEmpty {
                    Text("登记目录中尚无Spark设备，请先核对服务目录。").foregroundStyle(.secondary)
                } else if let report, current {
                    Text("设备：" + (catalog?.nodes[report.nodeID]?.label ?? report.nodeID) + " · 登记修订\(report.registryRevision)").font(.caption)
                    Text(nodeStorageStatus(report.status)).font(.headline)
                    if let inventory = report.inventory, inventory.supported {
                        TimelineView(.periodic(from: Date(), by: 5)) { context in
                            Text(report.isFresh(at: context.date) ? "本次采样在60秒内；数据不会自动重新扫描。" : "采样已过期或设备时钟存在偏差，请重新读取。")
                                .font(.caption).foregroundStyle(report.isFresh(at: context.date) ? Color.secondary : Color.orange)
                        }
                        Text("节点采样 " + Date(timeIntervalSince1970: inventory.sampledAt).formatted(date: .numeric, time: .standard)).font(.caption).foregroundStyle(.secondary)
                        inventoryContent(inventory)
                    } else {
                        Text(report.status == "unsupported" ? "当前节点类型尚不支持容量采集。" : "节点连接或组件读取未确认；这不代表设备关机或容量为零。").foregroundStyle(.secondary)
                    }
                    Text("协调回执 " + Date(timeIntervalSince1970: report.receivedAt).formatted(date: .numeric, time: .standard)).font(.caption).foregroundStyle(.secondary)
                } else if report != nil {
                    Text("管理身份、设备或登记目录已变化，请重新读取所选设备。").foregroundStyle(.secondary)
                } else if !loading {
                    Text("尚未读取所选设备的容量。").foregroundStyle(.secondary)
                }
            }.padding(8).frame(maxWidth: .infinity, alignment: .leading)
        }
        .task { await load() }
    }
    @ViewBuilder private func inventoryContent(_ inventory: NodeStorageInventory) -> some View {
        Grid(alignment: .leading, horizontalSpacing: 20, verticalSpacing: 8) {
            GridRow { Text("登记分类"); Text("逻辑大小"); Text("已分配空间"); Text("文件数 / 状态") }.font(.caption).foregroundStyle(.secondary)
            ForEach(["model_weights", "node_logs", "node_caches"], id: \.self) { key in
                if let category = inventory.categories[key] {
                    GridRow {
                        Text(nodeStorageKind(key)); Text(nodeStorageSize(category.counts.logicalBytes)); Text(nodeStorageSize(category.counts.allocatedBytes))
                        Text((category.counts.files.map(String.init) ?? "未知") + " / " + nodeStorageStatus(category.status))
                    }
                }
            }
        }
        if let counts = inventory.uniqueCounts {
            Text("登记文件去重合计：逻辑 " + nodeStorageSize(counts.logicalBytes) + "，已分配 " + nodeStorageSize(counts.allocatedBytes) + "；" + String(counts.files ?? 0) + "个文件。").font(.callout)
            if inventory.nonexclusiveFiles ?? 0 > 0 { Text("其中\(inventory.nonexclusiveFiles ?? 0)个文件有多个硬链接；不能按独占空间清理。").font(.caption).foregroundStyle(.secondary) }
        }
        ForEach(inventory.filesystems) { system in
            Text("登记目录所在文件系统 \(system.id)：" + nodeStorageSize(system.availableBytes) + " 可用 / " + nodeStorageSize(system.totalBytes)).font(.callout)
        }
        DisclosureGroup("登记目录明细（\(inventory.roots.count)项）") {
            ScrollView {
                VStack(alignment: .leading, spacing: 10) {
                    ForEach(inventory.roots.keys.sorted(), id: \.self) { id in
                        if let root = inventory.roots[id] {
                            Text(nodeStorageKind(root.category) + " · " + nodeStorageStatus(root.status)).font(.caption.bold())
                            Text(root.path).font(.caption.monospaced()).textSelection(.enabled)
                            Text("逻辑 " + nodeStorageSize(root.counts.logicalBytes) + " / 已分配 " + nodeStorageSize(root.counts.allocatedBytes)).font(.caption)
                            if !root.reasons.isEmpty { Text(root.reasons.map(nodeStorageReason).joined(separator: "；")).font(.caption).foregroundStyle(.orange) }
                        }
                    }
                }.frame(maxWidth: .infinity, alignment: .leading)
            }.frame(maxHeight: 220)
        }
        Text("Docker镜像：" + nodeStorageStatus(inventory.dockerStatus) + " · 镜像层合计 " + nodeStorageSize(inventory.layersBytes)).font(.callout)
        if inventory.dockerStatus == "available" || inventory.dockerStatus == "partial" {
            DisclosureGroup("镜像明细（\(inventory.images.count)项）") {
                VStack(alignment: .leading, spacing: 10) {
                    ForEach(Array(inventory.images.dropFirst(imagePage * 20).prefix(20))) { image in
                        Text(image.id).font(.caption.monospaced()).textSelection(.enabled)
                        Text("逻辑 " + nodeStorageSize(image.logicalBytes) + " · 共享 " + nodeStorageSize(image.sharedBytes) + " · 独占估计 " + nodeStorageSize(image.uniqueBytes) + " · 容器引用 " + (image.containerReferences.map(String.init) ?? "未知")).font(.caption)
                    }
                    HStack {
                        Button("上一页镜像") { imagePage -= 1 }.disabled(imagePage == 0)
                        Text("第\(imagePage + 1)页 · 每页最多20项").font(.caption)
                        Button("下一页镜像") { imagePage += 1 }.disabled((imagePage + 1) * 20 >= inventory.images.count)
                    }
                }
            }
        }
        DisclosureGroup("统计覆盖与限制") {
            VStack(alignment: .leading, spacing: 6) { ForEach(inventory.limitations, id: \.self) { Text(nodeStorageLimitation($0)).font(.caption).foregroundStyle(.secondary) } }
        }
    }
    private func load() async {
        guard !loading else { return }; loading = true; report = nil; error = nil; imagePage = 0
        defer { loading = false }
        let session = store.controlGeneration
        do {
            let client = try store.management(), latest: ControllerCapabilities = try await client.call("system.capabilities")
            guard session == store.controlGeneration else { return }
            caps = latest; controller = client.node; generation = session
            guard latest.allowsNodeStorageRead else { catalog = nil; return }
            let directory: ServiceCatalog = try await client.call("catalog.get")
            guard session == store.controlGeneration else { return }
            catalog = directory
            let choices = directory.nodes.keys.filter { directory.nodes[$0]?.role == "spark" }.sorted()
            if !choices.contains(selected) { selected = choices.first ?? "" }
            guard !selected.isEmpty else { return }
            let request = try NodeStorageRequest(nodeID: selected, catalog: directory, capabilities: latest)
            let value = try await request.read { try await client.call("storage.node", $0) }
            guard session == store.controlGeneration, client.node == (try? store.management().node), selected == request.nodeID else { return }
            report = value
        } catch is CancellationError { }
        catch { if session == store.controlGeneration { self.error = error.localizedDescription } }
    }
}
