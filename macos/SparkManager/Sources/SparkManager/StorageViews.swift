import SwiftUI
import SparkCore

private typealias StorageState<Value> = SwiftUI.State<Value>
private func storageSize(_ n: Int) -> String { ByteCountFormatter.string(fromByteCount: Int64(n), countStyle: .file) }
private func storageState(_ s: String) -> String {
    ["available": "文件可用", "missing": "文件缺失", "changed": "文件身份变化", "cleaning": "清理中或等待核查", "removed": "已清理，历史保留"][s] ?? s
}
private func storageReason(_ s: String) -> String {
    ["latest_backup": "最新备份受保护", "retained_backup_unconfirmed": "无法确认另一份保留备份", "referenced": "仍有核验、下载或备份操作引用", "digest_mismatch": "所选归档摘要已变化", "file_unconfirmed": "无法确认文件身份或完整摘要", "available": "文件可用", "missing": "原归档文件缺失", "changed": "原归档身份变化", "cleaning": "原清理尚未收尾", "removed": "原归档已被清理"][s] ?? ("当前无法识别的保护原因：" + s)
}
private func storageCategory(_ s: String) -> String {
    ["model_weights": "模型权重", "docker_images": "Docker镜像", "node_logs": "节点日志", "node_caches": "节点缓存", "offline_restore_copies": "离线恢复副本"][s] ?? s
}
private struct StorageReview: Identifiable {
    let id = UUID()
    let artifact: StorageArtifact
    let plan: StorageCleanupPlan
    let receivedAt: Date
    let controller: NodeConnection
    let identity: String
    let generation: UUID
}

struct StorageConsoleView: View {
    @EnvironmentObject var store: AppStore
    @StorageState private var summary: StorageSummary?
    @StorageState private var items: [StorageArtifact] = []
    @StorageState private var next: Int?
    @StorageState private var cursors: [Int?] = [nil]
    @StorageState private var caps: ControllerCapabilities?
    @StorageState private var controller: NodeConnection?
    @StorageState private var generation: UUID?
    @StorageState private var receivedAt: Date?
    @StorageState private var loading = false
    @StorageState private var previewing = false
    @StorageState private var error: String?
    @StorageState private var review: StorageReview?
    private var current: Bool {
        generation == store.controlGeneration && controller == (try? store.management().node) && caps?.identity == store.capabilities?.identity && error == nil
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            ModelDownloadConsoleView()
            NodeStorageConsoleView()
            GroupBox("协调节点存储") {
                VStack(alignment: .leading, spacing: 12) {
                    Text("当前统计管理配置归档及其所在文件系统。节点上的其他资产仍需分别接入，未取得的数据不按零计算。").font(.callout)
                    Button("重新读取存储") { cursors = [nil]; Task { await load() } }.disabled(loading || previewing)
                    if loading { ProgressView().controlSize(.small) }
                    if let summary {
                        Grid(alignment: .leading, horizontalSpacing: 32, verticalSpacing: 8) {
                            GridRow { Text("所在文件系统"); Text(storageSize(summary.freeBytes) + " 可用 / " + storageSize(summary.totalBytes)) }
                            GridRow { Text("可确认的管理归档"); Text(storageSize(summary.availableBackupBytes)) }
                            GridRow { Text("本次统计登记数量"); Text("\(summary.registeredBackups)份" + (summary.complete ? "" : " · 统计尚未完整")) }
                        }
                        if !summary.uncovered.isEmpty { Text("尚未覆盖：" + summary.uncovered.map(storageCategory).joined(separator: "、")).font(.caption).foregroundStyle(.secondary) }
                    } else if caps == nil {
                        Text("尚未取得管理节点的存储能力和容量数据，请核对连接后重试。").foregroundStyle(.secondary)
                    } else if caps?.allowsStorageRead != true {
                        Text(caps?.storage == true ? "请使用管理员身份读取私有归档信息。" : "当前组件未提供存储管理能力，尚未取得容量数据。").foregroundStyle(.secondary)
                    }
                    if let receivedAt { Text("最近读取 " + receivedAt.formatted(date: .numeric, time: .standard)).font(.caption).foregroundStyle(.secondary) }
                    if let error { Text("读取或预览未完成，已有内容可能过期：" + error).foregroundStyle(.orange).textSelection(.enabled) }
                }.padding(8).frame(maxWidth: .infinity, alignment: .leading)
            }
            if caps?.allowsStorageRead == true {
                GroupBox("管理归档与清理") {
                    VStack(alignment: .leading, spacing: 12) {
                        Text("只清理应用已登记的归档。最新备份、正在核验或近期下载的归档受保护；清理不会删除历史任务，也不会启动或停止服务。").font(.callout)
                        if items.isEmpty && receivedAt != nil { Text("本页没有归档登记。") }
                        ForEach(items) { item in
                            HStack(alignment: .top) {
                                VStack(alignment: .leading, spacing: 5) {
                                    Text(Date(timeIntervalSince1970: item.createdAt).formatted(date: .numeric, time: .standard)).font(.headline)
                                    Text(storageSize(item.bytes) + " · " + storageState(item.state)).font(.caption)
                                    Text(item.id).font(.caption.monospaced()).textSelection(.enabled)
                                }
                                Spacer()
                                Button("清理预览") { Task { await preview(item) } }.disabled(!current || loading || previewing || item.state != "available")
                            }.padding(8)
                        }
                        HStack {
                            Button("较新一页") { cursors.removeLast(); Task { await load() } }.disabled(cursors.count <= 1 || loading || previewing)
                            Text("第\(cursors.count)页 · 每页最多50份").font(.caption).foregroundStyle(.secondary)
                            Button("较早一页") { if let next { cursors.append(next); Task { await load() } } }.disabled(next == nil || loading || previewing)
                            if previewing { ProgressView().controlSize(.small) }
                        }
                    }.padding(8)
                }
            }
            BackupConsoleView()
        }
        .task { await load() }
        .sheet(item: $review) { value in StorageReviewView(review: value).environmentObject(store) }
    }
    private func load() async {
        guard !loading else { return }; loading = true; defer { loading = false }
        let session = store.controlGeneration, before = cursors.last ?? nil
        do {
            let client = try store.management(), latest: ControllerCapabilities = try await client.call("system.capabilities")
            guard session == store.controlGeneration else { return }
            if cursors.count > 1, caps?.identity != latest.identity { throw ValidationError("认证身份已变化，请重新读取第一页") }
            caps = latest; controller = client.node; generation = session
            guard latest.allowsStorageRead else { summary = nil; items = []; next = nil; receivedAt = nil; error = nil; return }
            let value: StorageSummary = try await client.call("storage.summary")
            var params: [String: RPCValue] = ["limit": .int(50)]; if let before { params["before"] = .int(before) }
            let page: StoragePage = try await client.call("storage.list", params); try page.validate(limit: 50, before: before)
            guard session == store.controlGeneration else { return }
            summary = value; items = page.items; next = page.nextBefore; receivedAt = Date(); error = nil
        } catch { if session == store.controlGeneration { self.error = error.localizedDescription } }
    }
    private func preview(_ artifact: StorageArtifact) async {
        guard current, !previewing, let controller, let generation, let identity = caps?.identity else { return }
        previewing = true; defer { previewing = false }
        do {
            let preview = try await StorageCleanupPlan.read(artifact: artifact, fetch: { try await ManagementClient(node: controller).call("storage.cleanup.preview", artifact.previewParameters) })
            guard current, generation == store.controlGeneration else { return }
            review = StorageReview(artifact: artifact, plan: preview.plan, receivedAt: preview.requestStartedAt, controller: controller, identity: identity, generation: generation)
        } catch { if generation == store.controlGeneration { self.error = error.localizedDescription } }
    }
}

private struct StorageReviewView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    @StorageState private var sending = false
    @StorageState private var notice: String?
    let review: StorageReview
    private func available(at now: Date) -> Bool {
        review.plan.eligible && (0...120).contains(now.timeIntervalSince(review.receivedAt)) && review.generation == store.controlGeneration && review.identity == store.capabilities?.identity && review.controller == (try? store.management().node) && store.capabilities?.allowsStorageCleanup == true && !sending && !store.submissionInFlight && store.pendingSubmission == nil && store.submissionStorageError == nil
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack { Text("清理管理归档预览").font(.title2.bold()); Spacer(); Button("关闭") { dismiss() }.disabled(sending) }
            ScrollView {
                VStack(alignment: .leading, spacing: 10) {
                    Text("归档：" + review.plan.backupId).font(.caption.monospaced()).textSelection(.enabled)
                    Text("原文件大小：" + storageSize(review.plan.bytes))
                    Text("SHA-256：" + review.plan.sha256).font(.caption.monospaced()).textSelection(.enabled)
                    if let retained = review.plan.retainedBackupId { Text("保留备份：" + retained).font(.caption.monospaced()).textSelection(.enabled) }
                    if review.plan.eligible { Label("本次检查符合清理条件", systemImage: "checkmark.shield") }
                    else { ForEach(review.plan.reasons, id: \.self) { Text(storageReason($0)).foregroundStyle(.orange) } }
                    ForEach(Array(review.plan.references.enumerated()), id: \.offset) { _, ref in
                        if case let .string(kind)? = ref["kind"] {
                            Text(kind == "recent_download" ? "近期下载保护仍有效" : kind == "verification_task" ? "原归档仍被核验任务引用" : "另一备份操作持有资源锁").font(.caption)
                            if case let .string(task)? = ref["task_id"] { Text(task).font(.caption.monospaced()).textSelection(.enabled) }
                        }
                    }
                    Text("确认后清理协调节点上的这一份归档，保留历史登记和任务。此操作不能撤销；已有Mac下载副本保持。文件系统实际可用空间变化需重新读取确认。").font(.callout)
                    if let notice { Text(notice).font(.caption).foregroundStyle(.secondary) }
                }.frame(maxWidth: .infinity, alignment: .leading)
            }
            TimelineView(.periodic(from: Date(), by: 1)) { context in
                HStack {
                    Text(available(at: context.date) ? "确认有效期剩余\(max(0, 120-Int(context.date.timeIntervalSince(review.receivedAt))))秒" : "当前不可提交；过期或条件变化后请关闭并重新预览。").font(.caption).foregroundStyle(.secondary)
                    Spacer()
                    Button("确认清理这一份归档", role: .destructive) {
                        sending = true; notice = nil
                        Task {
                            let result = await store.submitStorageCleanup(review.plan, artifact: review.artifact, controller: review.controller, identity: review.identity, generation: review.generation, receivedAt: review.receivedAt)
                            sending = false
                            if result.accepted { dismiss() }
                            else { notice = result.notice }
                        }
                    }.disabled(!available(at: context.date))
                }
            }
        }.padding(24).frame(width: 680, height: 470)
    }
}
