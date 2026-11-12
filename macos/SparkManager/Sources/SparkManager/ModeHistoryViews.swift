import SwiftUI
import SparkCore

private typealias HistoryState<Value> = SwiftUI.State<Value>

struct ModeHistoryReview: Identifiable {
    let id = UUID()
    let mode: ModeRevision
    let connectionGeneration: UUID
}

struct ModeHistoryView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let review: ModeHistoryReview
    @HistoryState private var revisionText = ""
    @HistoryState private var selected: ModeRevision?
    @HistoryState private var restoring: ModeRevision?
    @HistoryState private var loading = false
    @HistoryState private var error: String?
    @HistoryState private var requestToken = UUID()

    private var requested: Int? {
        guard let revision = Int(revisionText.trimmingCharacters(in: .whitespaces)),
              (try? ModeHistory.request(mode: review.mode, revision: revision)) != nil else { return nil }
        return revision
    }
    private var sameConnection: Bool { review.connectionGeneration == store.controlGeneration }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("模式历史与差异").font(.title2.bold()).accessibilityAddTraits(.isHeader)
            Text(review.mode.name + " · 打开时最新修订\(review.mode.revision)").font(.headline)
            Text("按确切编号读取历史；比较配置不代表设备已按模板运行。移除服务目标表示不再指定它的状态，不等于停止服务。").font(.callout).foregroundStyle(.secondary)
            HStack {
                Text("修订")
                TextField("1至\(review.mode.revision)", text: $revisionText).frame(width: 120).disabled(loading || !sameConnection)
                    .onSubmit { if let requested { Task { await read(requested) } } }
                Button("读取") { if let requested { Task { await read(requested) } } }.disabled(loading || requested == nil || !sameConnection)
                Button("上一修订") { if let requested, requested > 1 { Task { await read(requested-1) } } }.disabled(loading || (requested ?? 1) <= 1 || !sameConnection)
                Button("下一修订") { if let requested, requested < review.mode.revision { Task { await read(requested+1) } } }.disabled(loading || requested == nil || (requested ?? review.mode.revision) >= review.mode.revision || !sameConnection)
                Spacer()
                if loading { ProgressView().controlSize(.small) }
            }
            if !sameConnection { Text("管理连接已切换，请关闭本页后重新读取历史。").foregroundStyle(.orange) }
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            ScrollView {
                if let selected {
                    VStack(alignment: .leading, spacing: 14) {
                        Text("已读取修订\(selected.revision)：" + selected.name).font(.headline)
                        Text("当前登记目录：\(store.serviceCatalog?.registryRevision.map(String.init) ?? "未读取")；历史绑定目录：\(selected.catalogRevision.map(String.init) ?? "未绑定")。恢复草稿将重新校验并绑定当前目录。").font(.caption).foregroundStyle(.secondary)
                        difference(selected)
                        if selected.revision < review.mode.revision {
                            if let issue = restorationIssue(selected) { Text(issue).foregroundStyle(.orange) }
                            Button("以此配置创建新修订…") {
                                guard restorationIssue(selected) == nil else { return }
                                restoring = selected
                            }.disabled(restorationIssue(selected) != nil)
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading)
                } else if !loading { Text("尚未读取所选修订").foregroundStyle(.secondary) }
            }
            HStack { Spacer(); Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction) }
        }.padding(24).frame(width: 780, height: 600)
        .task { await read(review.mode.revision) }
        .onChange(of: store.controlGeneration) { _, _ in requestToken = UUID(); loading = false; selected = nil }
        .onDisappear { requestToken = UUID() }
        .sheet(item: $restoring) { source in ModeEditor(editing: review.mode, restoring: source).environmentObject(store) }
    }

    @ViewBuilder private func difference(_ selected: ModeRevision) -> some View {
        if let changes = try? ModeHistory.changes(current: review.mode, selected: selected) {
            if changes.isEmpty { Text("与打开时最新修订的配置相同。").foregroundStyle(.secondary) }
            else {
                Grid(alignment: .leading, horizontalSpacing: 18, verticalSpacing: 12) {
                    GridRow { Text("配置项").bold(); Text("当前修订\(review.mode.revision)").bold(); Text("所选修订\(selected.revision)").bold() }
                    ForEach(changes) { change in
                        GridRow { Text(label(change)); Text(value(change.before, change: change)); Text(value(change.after, change: change)) }
                    }
                }.textSelection(.enabled)
            }
        } else { Text("此模式包含当前应用无法完整解释的字段，请升级应用后比较或编辑。").foregroundStyle(.orange) }
    }
    private func label(_ change: ModeChange) -> String {
        if let id = change.serviceId { return store.serviceCatalog?.services[id]?.label ?? id }
        return ["name":"名称", "description":"说明", "scope":"作用设备", "catalog":"登记目录修订"][change.id] ?? change.id
    }
    private func value(_ text: String?, change: ModeChange) -> String {
        if change.serviceId != nil { return text.map { $0 == "running" ? "运行" : $0 == "stopped" ? "停止" : $0 } ?? "未指定（保持实际状态）" }
        guard let text, !text.isEmpty else { return change.id == "catalog" ? "未绑定" : "未填写" }
        return text
    }
    private func restorationIssue(_ selected: ModeRevision) -> String? {
        guard sameConnection else { return "管理连接已变化，请重新读取。" }
        guard store.capabilities?.allowsModeConfiguration(.modeSave) == true else { return "当前服务未提供持久模式编辑能力，或当前身份无权编辑。" }
        guard store.modes.first(where: { $0.id == review.mode.id })?.revision == review.mode.revision else { return "模式已更新或归档，请重新打开历史。" }
        guard let catalog = store.serviceCatalog else { return "请先读取当前登记目录。" }
        do { _ = try ModeDraft(restoring: selected, current: review.mode, catalog: catalog); return nil }
        catch { return error.localizedDescription }
    }
    @MainActor private func read(_ revision: Int) async {
        let token = UUID(); requestToken = token; loading = true; error = nil; selected = nil
        revisionText = String(revision)
        defer { if requestToken == token { loading = false } }
        do {
            guard sameConnection else { throw ValidationError("管理连接已切换，请重新打开历史") }
            let params = try ModeHistory.request(mode: review.mode, revision: revision)
            let result: ModeRevision = try await store.management().call("modes.get", params)
            guard requestToken == token, sameConnection, !Task.isCancelled else { return }
            try ModeHistory.validateResponse(mode: review.mode, revision: revision, response: result)
            selected = result
        } catch {
            guard requestToken == token, sameConnection, !Task.isCancelled else { return }
            self.error = error.localizedDescription
        }
    }
}
