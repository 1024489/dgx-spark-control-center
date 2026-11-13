import SwiftUI
import AppKit
import UniformTypeIdentifiers
import SparkCore

private typealias DiagnosticViewState<Value> = SwiftUI.State<Value>

struct DiagnosticConsoleView: View {
    @EnvironmentObject var store: AppStore
    @DiagnosticViewState private var package: DiagnosticPackage?
    @DiagnosticViewState private var origin: NodeConnection?
    @DiagnosticViewState private var generation: UUID?
    @DiagnosticViewState private var identity: String?
    @DiagnosticViewState private var loading = false
    @DiagnosticViewState private var error: String?
    @DiagnosticViewState private var savedURL: URL?
    private var current: Bool {
        guard let generation, generation == store.controlGeneration, let origin, let identity else { return false }
        return (try? store.management().node) == origin && store.capabilities?.identity == identity
    }
    var body: some View {
        GroupBox("诊断包") {
            VStack(alignment: .leading, spacing: 12) {
                Text("采集管理节点环境，并汇总当前登记、近期任务与各节点的最近采样。采集会留下诊断任务记录，不启停模型或服务。").font(.callout)
                HStack {
                    Button("生成诊断预览") { Task { await collect(creating: true) } }
                        .disabled(loading || store.submissionInFlight || store.pendingSubmission != nil || store.capabilities?.inspect != true)
                    if store.lastInspection != nil {
                        Button("读取原诊断结果") { Task { await collect(creating: false) } }.disabled(loading)
                    }
                    if loading { ProgressView().controlSize(.small); Text("正在读取原诊断任务…").font(.caption) }
                }
                if let package {
                    Text("预览 · " + package.createdAt.formatted(date: .numeric, time: .standard)).font(.headline)
                    Text("\(package.nodeCount)个本机连接摘要 · \(package.catalogNodeCount)个目录节点 · \(package.taskCount)条近期任务")
                    Text("登记目录：" + (package.catalogIncluded ? "已收录摘要" : "未能读取，包内标为缺失") + "；模式：" + (package.modesIncluded ? "已收录摘要" : "未能读取，包内标为缺失")).font(.caption)
                    Text("本机连接使用N编号，目录节点使用C编号；两者未核对物理身份，不合并。服务和模式也使用临时编号。保留数值、来源时间和状态，缺失保持未知；各项顺序读取，非同一事务快照。").font(.caption)
                    Text("不收录主机地址、用户名、路径、对象名称、凭据、提示词、回答、图片、完整环境变量或原始响应。日志仅含本次诊断的结构化阶段，不含服务原文日志、完整任务历史或资源历史。").font(.caption).foregroundStyle(.secondary)
                    Text("采集任务：" + package.inspectionTaskId).font(.caption.monospaced()).textSelection(.enabled)
                    Text("内容SHA-256：" + package.payloadSHA256).font(.caption.monospaced()).textSelection(.enabled)
                    HStack {
                        Button("保存诊断JSON…") { Task { await save(package) } }.disabled(loading || !current)
                        Text("摘要用于核对文件内容，不代表数字签名。").font(.caption).foregroundStyle(.secondary)
                    }
                    if !current { Text("原连接或身份已变化，请重新采集后保存。").foregroundStyle(.orange) }
                }
                if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
                if let savedURL {
                    HStack {
                        Text("已保存并核对：" + savedURL.lastPathComponent).font(.caption)
                        Button("在Finder中显示") { NSWorkspace.shared.activateFileViewerSelecting([savedURL]) }
                    }
                }
                if store.capabilities?.inspect != true { Text("当前身份或管理组件尚未提供诊断采集能力。").font(.caption).foregroundStyle(.secondary) }
                DiagnosticAccessHistoryView()
            }.frame(maxWidth: .infinity, alignment: .leading).padding(8)
        }
        .onChange(of: store.controlGeneration) { _, _ in clear() }
    }

    private func clear() { package = nil; origin = nil; generation = nil; identity = nil; savedURL = nil; error = nil }
    private func context(_ reference: InspectionReference, generation: UUID) throws {
        guard generation == store.controlGeneration, try store.management().node == reference.submission.controller,
              store.capabilities?.identity == reference.submission.identity else { throw ValidationError("原诊断连接或认证身份已变化") }
    }
    private func collect(creating: Bool) async {
        guard !loading else { return }
        clear(); loading = true; defer { loading = false }
        let session = store.controlGeneration
        do {
            let reference: InspectionReference
            if creating {
                guard let accepted = await store.inspectController() else { throw ValidationError(store.submissionNotice ?? "诊断请求尚未确认，请在待确认操作中查询原请求") }
                reference = accepted
            } else {
                guard let original = store.lastInspection else { throw ValidationError("没有原诊断任务，请先采集") }
                reference = original
            }
            try context(reference, generation: session)
            let client = ManagementClient(node: reference.submission.controller)
            var task: ManagedTask = try await client.call("tasks.get", ["task_id": .string(reference.taskId)])
            for _ in 0..<15 {
                try context(reference, generation: session)
                try reference.submission.validateAccepted(task, identity: reference.submission.identity)
                guard task.id == reference.taskId else { throw ValidationError("返回诊断任务编号不匹配") }
                if ["succeeded", "failed", "cancelled", "needs_attention"].contains(task.status) { break }
                try await Task.sleep(nanoseconds: 1_000_000_000)
                task = try await client.call("tasks.get", ["task_id": .string(reference.taskId)])
            }
            let checkpoints: [String: RPCValue] = try await client.call("tasks.result", ["task_id": .string(reference.taskId)])
            let events: [TaskEvent] = try await client.call("tasks.events", ["task_id": .string(reference.taskId)])
            let inspection = try DiagnosticInspection(reference: reference, task: task, checkpoints: checkpoints, events: events)
            var catalog: ServiceCatalog?
            var modes: [ModeRevision]?
            do { catalog = try await client.call("catalog.get") } catch { catalog = nil }
            do { modes = try await client.call("modes.list") } catch { modes = nil }
            let tasks: [ManagedTask] = try await client.call("tasks.list", ["limit": .int(100)])
            let capabilities: ControllerCapabilities = try await client.call("system.capabilities")
            try context(reference, generation: session)
            guard capabilities.identity == reference.submission.identity else { throw ValidationError("采集期间认证身份已变化") }
            let readings = store.config.nodes.map { node in
                let reading = store.readings[node.id]
                return DiagnosticNodeReading(id: node.id, sample: reading?.sample, receivedAt: reading?.receivedAt?.timeIntervalSince1970,
                                             cpuPercent: reading?.cpuPercent, collectionFailed: reading?.error != nil)
            }
            let result = try DiagnosticPackage(appVersion: Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "",
                                               build: Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String ?? "",
                                               capabilities: capabilities, catalog: catalog, modes: modes, tasks: tasks,
                                               readings: readings, inspection: inspection)
            package = result; origin = reference.submission.controller; generation = session; identity = capabilities.identity
        } catch { if session == store.controlGeneration { self.error = "诊断预览未完成：" + error.localizedDescription + "。已受理的原任务仍可从任务中心查看。" } }
    }
    private func save(_ package: DiagnosticPackage) async {
        guard current, let origin, let identity else { return }
        let panel = NSSavePanel()
        panel.allowedContentTypes = [.json]; panel.nameFieldStringValue = "Spark-诊断-" + Date().formatted(.iso8601.year().month().day().dateSeparator(.omitted)) + "-" + String(package.payloadSHA256.prefix(8)) + ".json"
        panel.message = "仅保存预览中的筛选内容。请选择新的文件名，已有文件不会被覆盖。"; panel.prompt = "保存诊断包"
        guard panel.runModal() == .OK, let url = panel.url else { return }
        loading = true; defer { loading = false }
        do {
            let capabilities: ControllerCapabilities = try await ManagementClient(node: origin).call("system.capabilities")
            guard current, capabilities.identity == identity else { throw ValidationError("保存前原连接或身份已变化") }
            try await Task.detached(priority: .utility) { try package.write(to: url) }.value
            guard current, self.package?.payloadSHA256 == package.payloadSHA256 else { throw ValidationError("原预览或连接已变化；文件已写入原预览内容，请重新核对") }
            savedURL = url; error = nil
        } catch { self.error = "诊断文件未确认保存：" + error.localizedDescription }
    }
}
