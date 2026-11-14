import SwiftUI
import UniformTypeIdentifiers
import SparkCore

private typealias SnapshotState<Value> = SwiftUI.State<Value>

private struct SnapshotDocument: FileDocument {
    static var readableContentTypes: [UTType] { [.json] }
    let data: Data
    init(data: Data) { self.data = data }
    init(configuration: ReadConfiguration) throws {
        guard let data = configuration.file.regularFileContents else { throw ValidationError("请选择普通JSON基线文件") }
        _ = try SystemSnapshotArchive(data: data); self.data = data
    }
    func fileWrapper(configuration: WriteConfiguration) throws -> FileWrapper { FileWrapper(regularFileWithContents: data) }
}

private struct SnapshotContext {
    let controller: NodeConnection, identity: String, role: String, generation: UUID, revision: Int
    @MainActor func matches(_ store: AppStore) -> Bool {
        generation == store.controlGeneration && controller == (try? store.management().node) &&
        identity == store.capabilities?.identity && role == store.capabilities?.role &&
        store.capabilities?.allowsSystemSnapshotRead == true && revision == store.serviceCatalog?.registryRevision
    }
}

struct SystemSnapshotConsoleView: View {
    @EnvironmentObject var store: AppStore
    @SnapshotState private var selected = ""
    @SnapshotState private var catalog: ServiceCatalog?
    @SnapshotState private var capabilities: ControllerCapabilities?
    @SnapshotState private var context: SnapshotContext?
    @SnapshotState private var report: SystemSnapshotReport?
    @SnapshotState private var baseline: SystemSnapshotArchive?
    @SnapshotState private var loading = false
    @SnapshotState private var captureRequested = false
    @SnapshotState private var workToken = UUID()
    @SnapshotState private var readUptime: Double?
    @SnapshotState private var importing = false
    @SnapshotState private var importContext: SnapshotContext?
    @SnapshotState private var exporting = false
    @SnapshotState private var exportContext: SnapshotContext?
    @SnapshotState private var exportData = Data()
    @SnapshotState private var error: String?
    @SnapshotState private var notice: String?
    private var nodes: [String] { catalog?.nodes.keys.filter { catalog?.nodes[$0]?.role == "spark" }.sorted() ?? [] }
    private var current: Bool { context?.matches(store) == true && report?.nodeID == selected }
    private var canImport: Bool { !loading && context?.matches(store) == true && !selected.isEmpty }

    var body: some View {
        TimelineView(.periodic(from: Date(), by: 5)) { tick in
            GroupBox("系统版本快照") {
                VStack(alignment: .leading, spacing: 12) {
                    Text("读取设备的版本与启动身份，保存维护前基线，再与后续读取逐项核对。读取与文件操作不执行升级、重启或恢复。")
                    HStack {
                        Picker("快照设备", selection: Binding(get: { selected }, set: { selected = $0; report = nil; readUptime = nil; error = nil; notice = nil })) {
                            if nodes.isEmpty { Text("尚无可选Spark设备").tag("") }
                            ForEach(nodes, id: \.self) { id in Text((catalog?.nodes[id]?.label ?? id) + "（" + id + "）").tag(id) }
                        }.frame(maxWidth: 320).disabled(loading || capabilities?.allowsSystemSnapshotRead != true)
                            .accessibilityIdentifier("system-snapshot.device")
                        Button("刷新设备列表") { schedule(capture: false) }.disabled(loading)
                        Button("读取当前快照") { schedule(capture: true) }.disabled(loading || selected.isEmpty || capabilities?.allowsSystemSnapshotRead != true)
                            .accessibilityIdentifier("system-snapshot.read")
                        if loading { ProgressView().controlSize(.small) }
                    }
                    if capabilities == nil { Text("尚未取得系统快照能力，请核对管理连接后刷新设备列表。").foregroundStyle(.secondary) }
                    else if capabilities?.allowsSystemSnapshotRead != true { Text("当前协调组件尚未提供兼容的系统快照能力，请先完成配套组件接入；尚未取得版本数据。").foregroundStyle(.secondary) }
                    if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
                    if let notice { Text(notice).font(.caption).foregroundStyle(.secondary) }
                    if let report, current {
                        if let snapshot = report.snapshot {
                            Text((snapshot.inventory.complete ? "已读取所列字段" : "仅取得部分字段，缺失值保持未知") + " · 采集于 " + date(snapshot.inventory.completedAt)).font(.callout)
                            if !fresh(snapshot, at: tick.date) { Text("此记录已过期或时钟不一致，可作历史保存；请重新读取后再比较当前状态。").foregroundStyle(.orange) }
                            Grid(alignment: .leading, horizontalSpacing: 18, verticalSpacing: 7) {
                                ForEach(SystemVersionField.allCases) { field in
                                    GridRow {
                                        Text(field.title).font(.caption).frame(width: 150, alignment: .leading)
                                        Text(snapshot.inventory.value(field.rawValue) ?? reason(snapshot.inventory.issues[field.rawValue])).font(.caption.monospaced()).textSelection(.enabled)
                                    }
                                }
                            }
                            Text("来源摘要：" + snapshot.sha256).font(.caption.monospaced()).textSelection(.enabled)
                        } else { Text("未取得该设备的系统快照；节点可能缺少对应能力或连接未完成，不能据此判断设备已关机。").foregroundStyle(.orange) }
                    } else if report != nil { Text("原连接、身份、设备或登记目录已变化，原快照已隐藏；请重新读取。").foregroundStyle(.orange) }
                    HStack {
                        Button("保存本次快照…") { prepareExport() }.disabled(loading || !current || report?.snapshot == nil)
                            .accessibilityIdentifier("system-snapshot.export")
                        Button("载入本地基线…") { importContext = context; error = nil; notice = nil; importing = true }.disabled(!canImport)
                            .accessibilityIdentifier("system-snapshot.import")
                        if baseline != nil { Button("清除基线") { baseline = nil; error = nil; notice = nil } }
                    }
                    Text("文件包含版本、启动身份及来源摘要，不包含连接地址或凭据。摘要校验不证明文件真实来源，文件不能作为执行维护的授权。").font(.caption).foregroundStyle(.secondary)
                    if let baseline {
                        Text("已载入基线：" + baseline.snapshot.nodeID + " · " + date(baseline.snapshot.inventory.completedAt)).font(.callout)
                        if let snapshot = report?.snapshot, current, fresh(snapshot, at: tick.date) {
                            difference(baseline: baseline, snapshot: snapshot)
                        } else { Text("读取同一设备的新鲜快照后，才显示与基线的差异。").font(.caption).foregroundStyle(.secondary) }
                    }
                }.frame(maxWidth: .infinity, alignment: .leading).padding(8)
            }
        }
        .task(id: workToken) { await load(capture: captureRequested) }
        .fileImporter(isPresented: $importing, allowedContentTypes: [.json]) { result in
            do {
                let url = try result.get(); guard let source = importContext, source.matches(store) else { throw ValidationError("原导入连接已变化，请重新载入") }
                let access = url.startAccessingSecurityScopedResource(); defer { if access { url.stopAccessingSecurityScopedResource() } }
                let value = try SystemSnapshotArchive.read(url: url)
                try value.validateScope(controller: source.controller, identity: source.identity)
                guard source.matches(store), value.snapshot.nodeID == selected else { throw ValidationError("基线不是当前所选设备或原读取范围已变化") }
                baseline = value; error = nil; notice = "基线已载入，仅用于版本比较；未执行维护。"
            } catch { self.error = "基线未载入：" + error.localizedDescription }
        }
        .fileExporter(isPresented: $exporting, document: SnapshotDocument(data: exportData), contentType: .json, defaultFilename: "Spark-系统版本快照") { result in
            switch result {
            case .success: notice = exportContext?.matches(store) == true ? "本次快照文件已保存。" : "原来源快照已保存；当前管理范围已变化，请重新读取。"
            case .failure(let failure): error = "快照未保存：" + failure.localizedDescription
            }
        }
    }
    private func date(_ time: Double) -> String { Date(timeIntervalSince1970: time).formatted(date: .numeric, time: .standard) }
    private func reason(_ value: String?) -> String { ["unavailable": "未取得", "invalid": "值未通过校验", "boot_changed": "采集中启动身份变化"][value ?? ""] ?? "未知" }
    private func fresh(_ snapshot: SystemVersionSnapshot, at now: Date) -> Bool {
        guard let readUptime else { return false }
        return snapshot.isFresh(at: now) && (0...60).contains(ProcessInfo.processInfo.systemUptime - readUptime)
    }
    @ViewBuilder private func difference(baseline: SystemSnapshotArchive, snapshot: SystemVersionSnapshot) -> some View {
        if let source = context {
            let result: Result<SystemVersionDifference, Error> = Result {
                try baseline.validateScope(controller: source.controller, identity: source.identity)
                return try baseline.snapshot.compared(to: snapshot)
            }
            switch result {
            case .failure(let failure): Text("暂不能比较：" + failure.localizedDescription + "；请核对设备，并重新读取较晚的快照。").foregroundStyle(.orange)
            case .success(let value):
                Text("基线与本次快照差异").font(.headline)
                if value.registryChanged { Text("两份记录的登记目录修订不同，差异不应直接归因于系统维护。").font(.caption).foregroundStyle(.orange) }
                Grid(alignment: .leading, horizontalSpacing: 12, verticalSpacing: 8) {
                    GridRow { Text("字段"); Text("基线"); Text("本次读取"); Text("核对") }.font(.caption.bold())
                    ForEach(value.fields) { field in
                        GridRow {
                            Text(SystemVersionField(rawValue: field.id)?.title ?? field.id).font(.caption)
                            Text(field.before ?? "未知").font(.caption.monospaced()).lineLimit(3).help(field.before ?? "未知").textSelection(.enabled)
                            Text(field.after ?? "未知").font(.caption.monospaced()).lineLimit(3).help(field.after ?? "未知").textSelection(.enabled)
                            Text(["changed": "有变化", "unchanged": "相同", "unknown": "无法核对"][field.status] ?? "未知").font(.caption).foregroundStyle(field.status == "unchanged" ? Color.secondary : Color.orange)
                        }
                    }
                }
                Text(value.bootChanged ? "观察到启动身份变化；尚未确认重启任务或业务恢复成功。" : "差异只反映两份版本记录，不代表升级完成或业务健康。").font(.caption).foregroundStyle(.secondary)
            }
        }
    }
    private func schedule(capture: Bool) { captureRequested = capture; workToken = UUID() }
    private func prepareExport() {
        do {
            guard current, let source = context, let snapshot = report?.snapshot else { throw ValidationError("当前读取范围已变化，请重新读取") }
            exportData = try SystemSnapshotArchive(snapshot: snapshot, controller: source.controller, identity: source.identity).encoded()
            exportContext = source; error = nil; notice = nil; exporting = true
        } catch { self.error = "快照未保存：" + error.localizedDescription }
    }
    private func load(capture: Bool) async {
        guard !loading else { return }; loading = true; report = nil; readUptime = nil; error = nil; notice = nil
        defer { loading = false }
        let session = store.controlGeneration
        do {
            let client = try store.management(), caps: ControllerCapabilities = try await client.call("system.capabilities")
            try Task.checkCancellation(); guard session == store.controlGeneration, client.node == (try? store.management().node) else { return }
            capabilities = caps
            guard caps.allowsSystemSnapshotRead else { catalog = nil; context = nil; return }
            let directory: ServiceCatalog = try await client.call("catalog.get")
            try Task.checkCancellation(); guard session == store.controlGeneration, client.node == (try? store.management().node), let revision = directory.registryRevision else { return }
            catalog = directory
            if !nodes.contains(selected) { selected = nodes.first ?? "" }
            let source = SnapshotContext(controller: client.node, identity: caps.identity, role: caps.role, generation: session, revision: revision); context = source
            guard capture, !selected.isEmpty else { return }
            guard source.matches(store) else { throw ValidationError("当前身份或登记目录仍在刷新，请重新读取") }
            let request = try SystemSnapshotRequest(nodeID: selected, catalog: directory, capabilities: caps)
            let value = try await request.read { try await client.call("maintenance.node", $0) }
            try Task.checkCancellation(); guard source.matches(store), selected == request.nodeID else { return }
            report = value; readUptime = ProcessInfo.processInfo.systemUptime
        } catch is CancellationError { }
        catch { if session == store.controlGeneration { self.error = "系统快照未读取：" + error.localizedDescription } }
    }
}
