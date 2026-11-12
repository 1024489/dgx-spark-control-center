import SwiftUI
import SparkCore
private typealias CatalogState<Value> = SwiftUI.State<Value>

struct ServiceCatalogView: View {
    @EnvironmentObject var store: AppStore
    @CatalogState private var editor: RegistryEditorContext?
    @CatalogState private var editorError: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            Text("模式从服务目录选择运行目标，资源预算按每台设备分别检查。").foregroundStyle(.secondary)
            HStack {
                Text("登记目录定义节点角色及受管服务；保存目录不启停服务。").font(.caption).foregroundStyle(.secondary)
                Spacer()
                Button("编辑登记目录") {
                    do { editor = RegistryEditorContext(controller: try store.management().node, generation: store.controlGeneration) }
                    catch { editorError = error.localizedDescription }
                }.disabled(store.capabilities?.allowsConfiguration(.registrySave) != true)
            }
            if let editorError { Text(editorError).foregroundStyle(.orange) }
            if store.capabilities?.allowsConfiguration(.registrySave) != true { Text("当前服务或身份没有持久目录编辑能力，目录保持只读。").font(.caption).foregroundStyle(.secondary) }
            if let error = store.controlError { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            if let catalog = store.serviceCatalog, let revision = catalog.registryRevision {
                Text("目录修订 \(revision) · \(catalog.nodes.count) 个节点 · \(catalog.services.count) 项服务").font(.callout)
                ForEach(catalog.nodes.keys.sorted(), id: \.self) { id in
                    if let node = catalog.nodes[id] {
                        HStack {
                            Label(node.label, systemImage: node.role == "spark" ? "desktopcomputer" : "network")
                            Spacer()
                            Text(SampleHealth.classify(online: node.online, sampledAt: node.sampledAt, now: Date().timeIntervalSince1970).rawValue).foregroundStyle(.secondary)
                            if node.role == "spark" { Text(node.memoryGib.map { $0.formatted(.number.precision(.fractionLength(1))) + " GiB" } ?? "容量未知").monospacedDigit() }
                        }
                    }
                }
                ForEach(catalog.services.keys.filter { store.matchesSearch(.service, objectId: $0) }.sorted(), id: \.self) { id in
                    if let service = catalog.services[id] {
                        GroupBox {
                            VStack(alignment: .leading, spacing: 10) {
                                HStack {
                                    Text(service.label).font(.headline)
                                    if service.protected { Label("受保护", systemImage: "lock.shield").font(.caption) }
                                    Spacer(); Text(status(service, catalog)).foregroundStyle(.secondary)
                                }
                                Text(id).font(.caption.monospaced()).foregroundStyle(.secondary).textSelection(.enabled)
                                ForEach(service.members.keys.sorted(), id: \.self) { nodeID in
                                    HStack {
                                        Text(catalog.nodes[nodeID]?.label ?? nodeID)
                                        Spacer()
                                        Text("预算 " + budget(service.allocations[nodeID] ?? nil)).font(.callout).foregroundStyle(.secondary)
                                    }
                                }
                                if !service.dependsOn.isEmpty { Text("依赖：" + service.dependsOn.map { catalog.services[$0]?.label ?? $0 }.joined(separator: "、")).font(.caption) }
                                if service.actions.isEmpty { Text("仅观察，尚未接管停启").font(.caption).foregroundStyle(.secondary) }
                            }.frame(maxWidth: .infinity, alignment: .leading).padding(8)
                        }
                    }
                }
            } else {
                ContentUnavailableView("尚无服务目录", systemImage: "square.stack.3d.up", description: Text("现有服务完成登记后，将在这里展示设备分工、依赖和运行状态，并可用于创建模式。"))
            }
        }.sheet(item: $editor) { context in RegistryEditorView(context: context).environmentObject(store) }
    }

    private func budget(_ value: Double?) -> String {
        value.map { $0.formatted(.number.precision(.fractionLength(1))) + " GiB" } ?? "未知"
    }

    private func status(_ service: ServiceCatalog.Service, _ catalog: ServiceCatalog) -> String {
        guard service.members.keys.allSatisfy({ id in
            guard let node = catalog.nodes[id] else { return false }
            return SampleHealth.classify(online: node.online, sampledAt: node.sampledAt, now: Date().timeIntervalSince1970) == .fresh
        }) else { return "状态待确认" }
        return ["running": "运行就绪", "stopped": "已停止", "loading": "未就绪", "unknown": "状态未知"][service.state] ?? "状态未知"
    }
}
