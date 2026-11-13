import SwiftUI
import AppKit
import Combine
import UniformTypeIdentifiers
import SparkCore

private typealias DownloadState<Value> = SwiftUI.State<Value>
private func downloadSize(_ value: Int) -> String { ByteCountFormatter.string(fromByteCount: Int64(value), countStyle: .file) }
private func downloadReason(_ value: String) -> String {
    ["network_or_source_unconfirmed": "网络或来源尚未确认", "authority_or_integrity_unconfirmed": "权限或文件完整性尚未确认", "insufficient_space": "可用空间不足", "pause_requested": "节点已响应暂停", "cancel_requested": "节点已响应取消"][value] ?? value
}
private func downloadConfirmationText(now: Date, started: Date, available: Bool, sending: Bool, unresolved: Bool) -> String {
    if sending { return "正在提交原请求，请等待回执。" }
    if unresolved { return "原请求尚待确认，请在主窗口查询原任务。" }
    if available { return "确认剩余\(max(0, 120-Int(now.timeIntervalSince(started))))秒" }
    return "条件已变化或确认过期，请关闭并重新预览。"
}
private struct DownloadReview: Identifiable {
    let id = UUID()
    let plan: ModelDownloadPlan
    let controller: NodeConnection
    let identity: String
    let generation: UUID
    let started: Date
}
private struct DownloadResumeReview: Identifiable {
    let id = UUID()
    let plan: ModelDownloadResumePlan
    let task: ManagedTask
    let controller: NodeConnection
    let identity: String
    let generation: UUID
    let started: Date
}

struct ModelDownloadConsoleView: View {
    @EnvironmentObject var store: AppStore
    @DownloadState private var nodeID = ""
    @DownloadState private var rootID = ""
    @DownloadState private var draft = ModelDownloadDraft()
    @DownloadState private var catalog: ModelDownloadCatalog?
    @DownloadState private var caps: ControllerCapabilities?
    @DownloadState private var controller: NodeConnection?
    @DownloadState private var generation: UUID?
    @DownloadState private var requestID = UUID()
    @DownloadState private var directoryReady = false
    @DownloadState private var loading = false
    @DownloadState private var previewing = false
    @DownloadState private var importing = false
    @DownloadState private var error: String?
    @DownloadState private var review: DownloadReview?
    private var nodes: [String] { store.serviceCatalog?.nodes.filter { $0.value.role == "spark" }.keys.sorted() ?? [] }
    private var current: Bool { generation == store.controlGeneration && controller == (try? store.management().node) && caps?.identity == store.capabilities?.identity && directoryReady && catalog?.nodeID == nodeID && nodes.contains(nodeID) }
    var body: some View {
        GroupBox("模型下载") {
            VStack(alignment: .leading, spacing: 14) {
                Text("文件直接下载到已登记的Spark目录，关闭Mac不会停止已受理任务。完整下载和校验完成后，仍需独立验证模型兼容性及部署。").font(.callout)
                HStack {
                    Button("刷新目录与下载能力") { Task { await store.refreshControl(); selectNode(); await load() } }.disabled(loading || previewing)
                    if loading || previewing { ProgressView().controlSize(.small) }
                }
                if caps == nil { Text("尚未取得下载能力，请核对管理连接后刷新。").foregroundStyle(.secondary) }
                else if caps?.allowsDownloadRead != true { Text(caps?.downloadTasks == true ? "模型下载需要管理员身份。" : "当前协调组件尚未接入模型下载。").foregroundStyle(.secondary) }
                if caps?.allowsDownloadRead == true {
                    Picker("目标Spark", selection: $nodeID) {
                        Text("选择设备").tag("")
                        ForEach(nodes, id: \.self) { node in Text(store.serviceCatalog?.nodes[node]?.label ?? node).tag(node) }
                    }.disabled(previewing)
                    if nodes.isEmpty { Text(store.serviceCatalog == nil ? "尚未取得登记目录，请刷新后重试。" : "当前没有已登记的Spark设备。").foregroundStyle(.secondary) }
                    if let catalog {
                        Picker("登记下载根", selection: $rootID) {
                            Text("选择目录").tag("")
                            ForEach(catalog.roots.keys.sorted(), id: \.self) { key in Text(key + " · " + (catalog.roots[key] ?? "")).tag(key) }
                        }.disabled(previewing)
                        Text("允许来源：" + catalog.allowedHosts.joined(separator: "、") + "；空间保留 " + downloadSize(catalog.reserveBytes)).font(.caption).foregroundStyle(.secondary)
                        if !catalog.canDownload { Text(catalog.roots.isEmpty ? "尚未登记下载根与来源，当前不能创建下载。" : "当前下载开关或节点能力未开放。").foregroundStyle(.orange) }
                        TextField("固定来源修订（40或64位提交摘要）", text: $draft.sourceRevision).textFieldStyle(.roundedBorder)
                        HStack {
                            Text("完整文件清单（\(draft.files.count)项）").font(.headline)
                            Spacer()
                            Button("导入清单…") { importing = true }.disabled(previewing || loading)
                            Button("添加文件") { draft.files.append(ModelDownloadFileDraft()) }.disabled(draft.files.count >= 512 || previewing)
                        }
                        ScrollView {
                            LazyVStack(spacing: 12) {
                                ForEach($draft.files) { $file in
                                    VStack(alignment: .leading, spacing: 7) {
                                        HStack {
                                            TextField("相对路径（如 model/config.json）", text: $file.path)
                                            Button(role: .destructive) { draft.files.removeAll { $0.id == file.id } } label: { Image(systemName: "minus.circle") }.accessibilityLabel("移除文件 " + (file.path.isEmpty ? "空白条目" : file.path))
                                        }
                                        TextField("已登记来源的HTTPS地址", text: $file.url)
                                        HStack { TextField("确切大小（字节）", text: $file.size).frame(width: 170); TextField("文件SHA-256", text: $file.sha256) }
                                    }.textFieldStyle(.roundedBorder).padding(10).background(.background, in: RoundedRectangle(cornerRadius: 8))
                                }
                            }
                        }.frame(minHeight: 150, maxHeight: 300).disabled(previewing)
                        HStack {
                            Text("清单须包含这一固定版本需要的全部文件；每项填写确切字节数与摘要。").font(.caption).foregroundStyle(.secondary)
                            Spacer()
                            Button("检查并预览下载") { Task { await preview() } }.disabled(!current || loading || previewing || rootID.isEmpty || !catalog.canDownload || caps?.allowsDownload(.downloadModel) != true || store.pendingSubmission != nil || store.submissionStorageError != nil)
                        }
                    }
                }
                if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            }.padding(8)
        }
        .task { selectNode(); await load() }
        .onChange(of: nodeID) { _, _ in rootID = ""; catalog = nil; Task { await load() } }
        .onChange(of: store.controlGeneration) { _, _ in catalog = nil; rootID = ""; caps = nil; review = nil; Task { await load() } }
        .fileImporter(isPresented: $importing, allowedContentTypes: [.json]) { result in
            do {
                let url = try result.get(); guard let catalog, current else { throw ValidationError("请先读取当前下载目录") }
                let access = url.startAccessingSecurityScopedResource(); defer { if access { url.stopAccessingSecurityScopedResource() } }
                let size = try url.resourceValues(forKeys: [.fileSizeKey]).fileSize
                guard let size, size <= 512*1024 else { throw ValidationError("清单文件超过512KiB或大小未知") }
                let handle = try FileHandle(forReadingFrom: url); defer { try? handle.close() }
                guard let data = try handle.read(upToCount: 512*1024+1) else { throw ValidationError("清单文件为空") }
                draft = try ModelDownloadDraft.importing(data, allowedHosts: catalog.allowedHosts); error = nil
            } catch { self.error = "导入未完成：" + error.localizedDescription }
        }
        .sheet(item: $review) { review in ModelDownloadReviewView(review: review).environmentObject(store) }
    }
    private func selectNode() { if !nodes.contains(nodeID) { nodeID = nodes.first ?? "" } }
    private func load() async {
        let call = UUID(), session = store.controlGeneration, selected = nodeID; requestID = call; loading = true; directoryReady = false
        defer { if requestID == call { loading = false } }
        do {
            let client = try store.management(), latest: ControllerCapabilities = try await client.call("system.capabilities")
            guard requestID == call, session == store.controlGeneration, selected == nodeID else { return }
            caps = latest; controller = client.node; generation = session; error = nil
            guard latest.allowsDownloadRead, !selected.isEmpty, nodes.contains(selected) else { catalog = nil; return }
            let value: ModelDownloadCatalog = try await client.call("downloads.catalog", ["node_id": .string(selected)])
            guard value.nodeID == selected else { throw ValidationError("下载目录不属于所选设备") }
            guard requestID == call, session == store.controlGeneration, selected == nodeID else { return }
            catalog = value; directoryReady = true
            if !value.roots.keys.contains(rootID) { rootID = value.roots.keys.sorted().first ?? "" }
        } catch { if requestID == call, session == store.controlGeneration { self.error = "读取下载目录未完成：" + error.localizedDescription } }
    }
    private func preview() async {
        guard current, !previewing, let catalog, let controller, let generation, let identity = caps?.identity else { return }
        let selected = nodeID, root = rootID; previewing = true; defer { previewing = false }
        do {
            let manifest = try draft.manifest(allowedHosts: catalog.allowedHosts)
            let result = try await ModelDownloadPlan.read(nodeID: selected, rootID: root, manifest: manifest, identity: identity, fetch: { try await ManagementClient(node: controller).call("downloads.preview", ["node_id": .string(selected), "root_id": .string(root), "manifest": .object(manifest.raw)]) })
            guard current, generation == store.controlGeneration, selected == nodeID, root == rootID else { return }
            error = nil
            review = DownloadReview(plan: result.plan, controller: controller, identity: identity, generation: generation, started: result.requestStartedAt)
        } catch { if generation == store.controlGeneration { self.error = "下载预览未完成：" + error.localizedDescription } }
    }
}

private struct ModelDownloadReviewView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let review: DownloadReview
    @DownloadState private var sending = false
    @DownloadState private var notice: String?
    private func available(_ now: Date) -> Bool {
        (0...120).contains(now.timeIntervalSince(review.started)) && review.generation == store.controlGeneration && review.controller == (try? store.management().node) && review.identity == store.capabilities?.identity && store.capabilities?.allowsDownload(.downloadModel) == true && !sending && !store.submissionInFlight && store.pendingSubmission == nil && store.submissionStorageError == nil
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack { Text("确认模型文件下载").font(.title2.bold()); Spacer(); Button("关闭") { dismiss() }.disabled(sending) }
            Text("目标：" + review.plan.nodeID + " / " + review.plan.rootID)
            Text(review.plan.rootPath).font(.caption.monospaced()).textSelection(.enabled)
            Text("\(review.plan.manifest.files.count)个文件 · " + downloadSize(review.plan.totalBytes) + " · 另保留 " + downloadSize(review.plan.reserveBytes))
            Text("当前未承诺可用空间；节点执行前及下载中仍会检查。文件完整下载后才核验登记，本操作不加载或部署模型。").font(.callout)
            ModelDownloadManifestView(manifest: review.plan.manifest)
            if let notice { Text(notice).foregroundStyle(.orange) }
            TimelineView(.periodic(from: Date(), by: 1)) { context in
                HStack {
                    Text(downloadConfirmationText(now: context.date, started: review.started, available: available(context.date), sending: sending || store.submissionInFlight, unresolved: store.pendingSubmission != nil || store.submissionStorageError != nil)).font(.caption).foregroundStyle(.secondary)
                    Spacer()
                    Button("确认下载") {
                        sending = true
                        Task {
                            do {
                                let operation = try OperationSubmission(download: review.plan, identity: review.identity, controller: review.controller, receivedAt: review.started)
                                if await store.submitDownload(operation, generation: review.generation) { dismiss() }
                                else { notice = store.submissionNotice }
                            } catch { notice = error.localizedDescription }
                            sending = false
                        }
                    }.disabled(!available(context.date))
                }
            }
        }.padding(24).frame(width: 760, height: 570)
    }
}

private struct ModelDownloadManifestView: View {
    let manifest: ModelDownloadManifest
    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("固定来源：" + manifest.sourceRevision).font(.caption.monospaced()).textSelection(.enabled)
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 12) {
                    ForEach(manifest.files) { file in
                        VStack(alignment: .leading, spacing: 4) {
                            Text(file.path + " · " + String(file.bytes) + "字节").font(.headline)
                            Text(file.url).font(.caption).textSelection(.enabled)
                            Text("SHA-256：" + file.sha256).font(.caption.monospaced()).textSelection(.enabled)
                        }.frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
            }
        }
    }
}

struct ModelDownloadTaskDetailsView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let reference: ManagedTask
    @DownloadState private var task: ManagedTask?
    @DownloadState private var manifest: ModelDownloadManifest?
    @DownloadState private var progress: ModelDownloadProgress?
    @DownloadState private var events: [TaskEvent] = []
    @DownloadState private var historyUnavailable = false
    @DownloadState private var historyNotice: String?
    @DownloadState private var control: ModelDownloadControlOutcome?
    @DownloadState private var caps: ControllerCapabilities?
    @DownloadState private var controller: NodeConnection?
    @DownloadState private var generation: UUID?
    @DownloadState private var loading = false
    @DownloadState private var working = false
    @DownloadState private var error: String?
    @DownloadState private var notice: String?
    @DownloadState private var receivedAt: Date?
    @DownloadState private var confirmingCancel = false
    @DownloadState private var review: DownloadResumeReview?
    private let timer = Timer.publish(every: 2, on: .main, in: .common).autoconnect()
    private var current: Bool { generation == store.controlGeneration && controller == (try? store.management().node) && caps?.identity == store.capabilities?.identity && error == nil }
    private var canOperate: Bool { current && !working && !loading && !store.submissionInFlight && store.pendingSubmission == nil && store.submissionStorageError == nil }
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack { Text("模型下载任务").font(.title2.bold()); Spacer(); Button("重新读取") { Task { await reload() } }.disabled(loading || working || generation != store.controlGeneration); Button("关闭") { dismiss() }.disabled(working) }
            if let control { Text(control.operation == .pauseDownload ? "暂停申请已受理；下方显示原下载的实际状态。" : "续传申请已受理；下方显示原下载的实际状态。").font(.callout) }
            if let task {
                Text(task.id).font(.caption.monospaced()).textSelection(.enabled)
                Text("目标：" + text(task.payload["node_id"]) + " / 登记根 " + text(task.payload["root_id"]) + " · " + taskStatus(task.status)).font(.headline)
                if let progress {
                    ProgressView(value: progress.totalBytes == 0 ? (progress.assetRegistered ? 1 : 0) : Double(progress.committedBytes)/Double(progress.totalBytes))
                    Text("已持久提交 " + downloadSize(progress.committedBytes) + " / " + downloadSize(progress.totalBytes))
                    if progress.assetRegistered { Label("完整下载已核验登记；尚未部署或加载模型", systemImage: "checkmark.shield") }
                    else if progress.nodeState == "succeeded" { Text("节点文件已到齐，资产登记尚未确认。").foregroundStyle(.orange) }
                    if let reason = progress.reason { Text(downloadReason(reason)).foregroundStyle(.orange) }
                } else { Text("尚未取得节点提交进度，不按零或已完成处理。").foregroundStyle(.secondary) }
                HStack {
                    Button("请求暂停") { Task { await pause(task) } }.disabled(!canOperate || !["queued", "checking", "running", "verifying", "needs_attention"].contains(task.status) || caps?.allowsDownload(.pauseDownload) != true)
                    Button("续传预览") { Task { await resume(task) } }.disabled(!canOperate || !["paused", "needs_attention"].contains(task.status) || caps?.allowsDownload(.resumeDownload) != true)
                    Button("取消原下载…", role: .destructive) { confirmingCancel = true }.disabled(!canOperate || !task.canRequestCancel || caps?.allowsDownload(.pauseDownload) != true)
                    if loading || working { ProgressView().controlSize(.small) }
                }
                Text("暂停和待核查会保留目录与资源锁。取消须节点确认关闭，已下载文件会保留。").font(.caption).foregroundStyle(.secondary)
            }
            if let receivedAt { Text("最近读取 " + receivedAt.formatted(date: .numeric, time: .standard)).font(.caption).foregroundStyle(.secondary) }
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            if let notice { Text(notice).foregroundStyle(.secondary).textSelection(.enabled) }
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    if let manifest { DisclosureGroup("原完整文件清单（\(manifest.files.count)项）") { ModelDownloadManifestView(manifest: manifest).frame(height: 220) } }
                    HStack {
                        Text("已读取事件（最近最多200条）").font(.headline)
                        Spacer()
                        if historyUnavailable { Button("重试读取历史") { historyUnavailable = false; Task { await reload() } }.disabled(loading || working || generation != store.controlGeneration) }
                    }
                    if let historyNotice { Text(historyNotice).font(.caption).foregroundStyle(.orange) }
                    ForEach(events) { event in
                        VStack(alignment: .leading, spacing: 4) { Text(taskStatus(event.status)).font(.headline); Text(event.message).font(.callout) }
                    }
                }
            }
        }.padding(24).frame(width: 760, height: 650)
        .task { generation = store.controlGeneration; await reload() }
        .onChange(of: store.controlGeneration) { _, _ in
            task = nil; manifest = nil; progress = nil; events = []; control = nil; review = nil; receivedAt = nil; caps = nil; controller = nil; notice = nil; historyNotice = nil; historyUnavailable = false
            error = "原管理连接已变化，请切回原连接并关闭重开这一任务。"
        }
        .onReceive(timer) { _ in Task { await reload(automatic: true) } }
        .sheet(item: $review) { value in ModelDownloadResumeReviewView(review: value).environmentObject(store) }
        .confirmationDialog("取消原下载任务", isPresented: $confirmingCancel, titleVisibility: .visible) {
            Button("确认取消原下载", role: .destructive) { Task { await cancel() } }
            Button("返回", role: .cancel) {}
        } message: { Text("将请求关闭这一原下载。已有文件保留，关闭证据尚未确认时任务和资源锁仍会保留；本操作不会删除模型文件。") }
    }
    private func text(_ value: RPCValue?) -> String { if case let .string(v) = value { return v }; return "未知" }
    private func reload(automatic: Bool = false) async {
        if automatic, let receivedAt, Date().timeIntervalSince(receivedAt) < 2 { return }
        guard let generation, generation == store.controlGeneration, !loading, !working else { return }
        loading = true; defer { loading = false }
        do {
            let client = try store.management(), latest: ControllerCapabilities = try await client.call("system.capabilities")
            guard latest.allowsDownloadRead else { throw ValidationError("当前身份或组件未提供下载详情能力") }
            let found: ManagedTask = try await client.call("tasks.get", ["task_id": .string(reference.id)])
            guard found.id == reference.id, found.actor == reference.actor, found.idemKey == reference.idemKey, found.action == reference.action else { throw ValidationError("原下载或控制申请身份已变化") }
            var outcome: ModelDownloadControlOutcome?
            if found.action != "download_model" {
                guard found.payload == reference.payload else { throw ValidationError("原下载控制申请参数已变化") }
                let values: [String: RPCValue] = try await client.call("tasks.result", ["task_id": .string(found.id)])
                outcome = try ModelDownloadControlOutcome(task: found, checkpoints: values)
            }
            let original: ManagedTask
            if let outcome { original = try await client.call("tasks.get", ["task_id": .string(outcome.downloadTaskID)]) }
            else { original = found }
            guard original.id == (outcome?.downloadTaskID ?? reference.id), original.action == "download_model" else { throw ValidationError("控制申请没有指向原下载") }
            let values: [String: RPCValue] = try await client.call("tasks.result", ["task_id": .string(original.id)])
            let latestProgress = try values["download-result"].map { _ in try ModelDownloadProgress(task: original, checkpoints: values) }
            let files = try ModelDownloadManifest(task: original)
            guard generation == store.controlGeneration else { return }
            task = original; manifest = files; progress = latestProgress; control = outcome; caps = latest; controller = client.node; receivedAt = Date(); error = nil
            if !historyUnavailable {
                do {
                    let after = events.last?.seq ?? 0
                    let history: [TaskEvent] = try await client.call("tasks.events", ["task_id": .string(original.id), "after": .int(after)])
                    guard generation == store.controlGeneration else { return }
                    guard history.allSatisfy({ $0.seq > after }), zip(history, history.dropFirst()).allSatisfy({ $0.seq < $1.seq }) else { throw ValidationError("下载事件顺序或范围无效") }
                    events = Array((events + history).suffix(200)); historyNotice = nil
                } catch {
                    if generation == store.controlGeneration {
                        historyUnavailable = true; historyNotice = "事件历史尚未完整读取：" + error.localizedDescription + "。任务状态与操作条件已单独核对。"
                    }
                }
            }
        } catch { if generation == store.controlGeneration { self.error = "读取下载尚未完成，已有内容可能过期：" + error.localizedDescription } }
    }
    private func pause(_ task: ManagedTask) async {
        guard canOperate, let generation, let controller, let identity = caps?.identity else { return }; notice = nil; working = true
        do {
            let operation = try OperationSubmission(action: .pauseDownload, payload: ["task_id": .string(task.id)], identity: identity, controller: controller)
            _ = await store.submitDownload(operation, generation: generation)
            if generation == store.controlGeneration { notice = store.submissionNotice }
        } catch { if generation == store.controlGeneration { notice = error.localizedDescription } }
        working = false; await reload()
    }
    private func resume(_ task: ManagedTask) async {
        guard canOperate, let generation, let controller, let identity = caps?.identity else { return }; notice = nil; working = true
        do {
            let result = try await ModelDownloadResumePlan.read(task: task, identity: identity, fetch: { try await ManagementClient(node: controller).call("downloads.resume.preview", ["task_id": .string(task.id)]) })
            guard current, generation == store.controlGeneration else { working = false; return }
            review = DownloadResumeReview(plan: result.plan, task: task, controller: controller, identity: identity, generation: generation, started: result.requestStartedAt)
        } catch { if generation == store.controlGeneration { notice = "续传预览尚未完成：" + error.localizedDescription } }
        working = false
    }
    private func cancel() async {
        guard canOperate, let task, let generation, let controller, let identity = caps?.identity else { return }; notice = nil; working = true
        _ = await store.cancelDownload(task, controller: controller, identity: identity, generation: generation)
        if generation == store.controlGeneration { notice = store.submissionNotice }
        working = false; await reload()
    }
}

private struct ModelDownloadResumeReviewView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let review: DownloadResumeReview
    @DownloadState private var sending = false
    @DownloadState private var notice: String?
    private func available(_ now: Date) -> Bool {
        (0...120).contains(now.timeIntervalSince(review.started)) && review.generation == store.controlGeneration && review.controller == (try? store.management().node) && review.identity == store.capabilities?.identity && store.capabilities?.allowsDownload(.resumeDownload) == true && !sending && !store.submissionInFlight && store.pendingSubmission == nil && store.submissionStorageError == nil
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack { Text("确认续传原下载").font(.title2.bold()); Spacer(); Button("关闭") { dismiss() }.disabled(sending) }
            Text(review.plan.taskID).font(.caption.monospaced()).textSelection(.enabled)
            Text("目标：" + review.plan.nodeID + " / " + review.plan.rootID)
            Text("原任务已提交 " + downloadSize(review.plan.committedBytes) + " / " + downloadSize(review.plan.totalBytes))
            Text(review.plan.reportRevision == nil ? "节点尚未开始，本次首次执行原下载任务。" : "继续使用原节点动作、文件清单和目录，从已确认位置继续。")
            Text("本次重新核对节点启动编号：" + review.plan.bootID).font(.caption.monospaced()).textSelection(.enabled)
            Text("确认后原下载重新排队。续传申请受理不等于文件下载或核验完成；新的暂停、取消或节点变化会使旧确认失效。").font(.callout)
            Spacer()
            if let notice { Text(notice).foregroundStyle(.orange) }
            TimelineView(.periodic(from: Date(), by: 1)) { context in
                HStack {
                    Text(downloadConfirmationText(now: context.date, started: review.started, available: available(context.date), sending: sending || store.submissionInFlight, unresolved: store.pendingSubmission != nil || store.submissionStorageError != nil)).font(.caption).foregroundStyle(.secondary)
                    Spacer()
                    Button("确认续传原任务") {
                        sending = true
                        Task {
                            do {
                                let operation = try OperationSubmission(resume: review.plan, task: review.task, identity: review.identity, controller: review.controller, receivedAt: review.started)
                                if await store.submitDownload(operation, generation: review.generation) { dismiss() }
                                else { notice = store.submissionNotice }
                            } catch { notice = error.localizedDescription }
                            sending = false
                        }
                    }.disabled(!available(context.date))
                }
            }
        }.padding(24).frame(width: 720, height: 420)
    }
}
