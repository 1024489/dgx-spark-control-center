import SwiftUI
import AppKit
import SparkCore

private typealias BackupState<Value> = SwiftUI.State<Value>

struct BackupConsoleView: View {
    @EnvironmentObject var store: AppStore
    @BackupState private var items: [BackupArtifact] = []
    @BackupState private var next: Int?
    @BackupState private var caps: ControllerCapabilities?
    @BackupState private var controller: NodeConnection?
    @BackupState private var generation: UUID?
    @BackupState private var loading = false
    @BackupState private var loaded = false
    @BackupState private var error: String?
    @BackupState private var confirming = false
    @BackupState private var selected: BackupArtifact?
    private var current: Bool {
        generation == store.controlGeneration && controller == (try? store.management().node) && caps?.identity == store.capabilities?.identity && error == nil
    }
    var body: some View {
        GroupBox("管理配置备份") {
            VStack(alignment: .leading, spacing: 12) {
                Text("备份管理数据库及必要配置，含任务、模式和私有连接信息；默认不含SSH私钥。模型权重、Dify业务数据和生成媒体需另行备份。").font(.callout)
                HStack {
                    Button("重新读取") { Task { await load() } }.disabled(loading)
                    Button("创建备份") { selected = nil; confirming = true }
                        .disabled(!current || caps?.allowsBackup(.createBackup) != true || store.submissionInFlight || store.pendingSubmission != nil || store.submissionStorageError != nil)
                    if loading { ProgressView().controlSize(.small) }
                }
                if caps == nil { Text("尚未取得管理节点的备份能力，请核对连接后重试。").foregroundStyle(.secondary) }
                else if caps?.backups != true { Text("当前管理组件尚未提供备份能力，未取得数据，不能判断为没有备份。").foregroundStyle(.secondary) }
                else if caps?.role != "admin" { Text("请使用管理员身份查看或下载配置备份。").foregroundStyle(.secondary) }
                else if loaded && items.isEmpty { Text("本次查询没有已完成备份。进行中的备份请到任务中心查看。") }
                ForEach(items) { artifact in
                    VStack(alignment: .leading, spacing: 6) {
                        Text(Date(timeIntervalSince1970: artifact.createdAt).formatted(date: .numeric, time: .standard)).font(.headline)
                        Text("大小：\(artifact.bytes)字节 · 创建者：" + artifact.owner).font(.caption)
                        Text(artifact.id).font(.caption.monospaced()).textSelection(.enabled)
                        Text("SHA-256：" + artifact.sha256).font(.caption.monospaced()).textSelection(.enabled)
                        HStack {
                            Button("核验离线恢复") { selected = artifact; confirming = true }
                                .disabled(!current || caps?.allowsBackup(.verifyBackup) != true || store.submissionInFlight || store.pendingSubmission != nil || store.submissionStorageError != nil)
                            Button("下载到Mac…") { save(artifact) }.disabled(!current || caps?.allowsBackupDownload != true || store.backupDownloading)
                        }
                    }.padding(8).frame(maxWidth: .infinity, alignment: .leading).background(.background, in: RoundedRectangle(cornerRadius: 8))
                }
                if next != nil { Button("读取更早备份") { Task { await load(more: true) } }.disabled(loading) }
                if store.backupDownloading {
                    if store.backupTransferIsCurrent { ProgressView(value: store.backupProgress) }
                    HStack { Text(store.backupTransferIsCurrent ? "正在下载并校验…\(Int(store.backupProgress*100))%" : "原连接的下载正在收尾…").font(.caption); Button("取消下载") { Task { await store.cancelBackupDownload() } } }
                }
                if store.backupTransferIsCurrent, let notice = store.backupNotice { Text(notice).font(.caption).textSelection(.enabled) }
                if store.backupTransferIsCurrent, let url = store.backupSavedURL { Button("在Finder中显示备份") { NSWorkspace.shared.activateFileViewerSelecting([url]) } }
                if let error { Text("读取未完成，已有内容可能过期：" + error).foregroundStyle(.orange) }
                Text("创建和核验由协调节点后台执行，关闭Mac不会取消已受理任务；下载需要保持Mac连接。离线恢复核验不会启动业务或重跑旧任务。").font(.caption).foregroundStyle(.secondary)
            }.padding(8)
        }
        .task { await load() }
        .confirmationDialog(selected == nil ? "创建管理配置备份" : "核验所选备份的离线恢复", isPresented: $confirming, titleVisibility: .visible) {
            Button(selected == nil ? "创建备份" : "开始隔离核验") { Task { await submit() } }
            Button("取消", role: .cancel) {}
        } message: {
            Text(selected == nil ? "归档会包含私有管理配置。完成后可下载到Mac，保存本身不恢复服务。" : "在协调节点的隔离目录核对数据库和配置，保留原任务与锁记录；不会应用到运行环境。")
        }
    }
    private func load(more: Bool = false) async {
        guard !loading else { return }; loading = true; defer { loading = false }
        let session = store.controlGeneration, before = more ? next : nil
        do {
            let client = try store.management(), currentCaps: ControllerCapabilities = try await client.call("system.capabilities")
            guard session == store.controlGeneration else { return }
            if more, caps?.identity != currentCaps.identity { throw ValidationError("认证身份已变化，请重新读取第一页") }
            caps = currentCaps; controller = client.node; generation = session
            guard currentCaps.backups == true, currentCaps.role == "admin" else { items = []; next = nil; loaded = false; error = nil; return }
            var params: [String: RPCValue] = ["limit": .int(50)]
            if let before { params["before"] = .int(before) }
            let page: BackupPage = try await client.call("backups.list", params)
            try page.validate(limit: 50, before: before)
            guard session == store.controlGeneration else { return }
            if more { guard Set(items.map(\.id)).isDisjoint(with: page.items.map(\.id)) else { throw ValidationError("备份跨页重复，请重新读取") } }
            items = more ? items + page.items : page.items; next = page.nextBefore; loaded = true; error = nil
        } catch { guard session == store.controlGeneration else { return }; self.error = error.localizedDescription }
    }
    private func submit() async {
        guard current, let controller, let generation, let identity = caps?.identity else { error = "请重新读取原备份连接和身份"; return }
        _ = await store.submitBackup(selected == nil ? .createBackup : .verifyBackup, artifact: selected, controller: controller, identity: identity, generation: generation)
        await load()
    }
    private func save(_ artifact: BackupArtifact) {
        guard current, let controller, let generation, let identity = caps?.identity else { return }
        let panel = NSSavePanel()
        panel.nameFieldStringValue = "Spark-管理备份-" + artifact.id.prefix(8) + ".sparkbackup"
        panel.message = "保存包含私有配置的完整备份。请选择新的文件名，已有文件不会被覆盖。"; panel.prompt = "下载备份"
        guard panel.runModal() == .OK, let url = panel.url else { return }
        Task { await store.downloadBackup(artifact, to: url, controller: controller, identity: identity, generation: generation) }
    }
}
