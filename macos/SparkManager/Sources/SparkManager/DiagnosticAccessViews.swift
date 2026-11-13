import SwiftUI
import SparkCore

private typealias DiagnosticAccessViewState<Value> = SwiftUI.State<Value>

struct DiagnosticAccessHistoryView: View {
    @EnvironmentObject var store: AppStore
    @DiagnosticAccessViewState private var page: DiagnosticAccessPage?
    @DiagnosticAccessViewState private var receivedAt: Date?
    @DiagnosticAccessViewState private var loading = false
    @DiagnosticAccessViewState private var error: String?
    private var permitted: Bool { store.capabilities?.canReadDiagnosticAccessAudit == true }

    var body: some View {
        DisclosureGroup("诊断结果访问记录") {
            VStack(alignment: .leading, spacing: 10) {
                Text("协调端每次交付诊断结果前记录认证身份、原任务、时间和内容摘要；审计不保存诊断原文。这里尚不包含Mac本地预览或文件导出记录。").font(.caption).foregroundStyle(.secondary)
                HStack {
                    Button("读取最新记录") { Task { await load(before: nil) } }.disabled(loading || !permitted)
                    if let next = page?.nextBefore {
                        Button("读取更早记录") { Task { await load(before: next) } }.disabled(loading || !permitted)
                    }
                    if loading { ProgressView().controlSize(.small) }
                }
                if !permitted {
                    Text("当前组件或身份未提供诊断访问审计查询，不能据此判断为没有访问记录。").font(.caption).foregroundStyle(.secondary)
                } else if let page {
                    if let receivedAt { Text("当前页读取于 " + receivedAt.formatted(date: .numeric, time: .standard) + " · 最多20条").font(.caption).foregroundStyle(.secondary) }
                    if page.items.isEmpty { Text("本次查询没有返回诊断结果访问记录。").font(.caption) }
                    ForEach(page.items) { item in
                        VStack(alignment: .leading, spacing: 4) {
                            Text("读取诊断结果 · " + Date(timeIntervalSince1970: item.at).formatted(date: .numeric, time: .standard)).font(.callout)
                            Text("认证身份：" + item.actor + " · " + item.role + " · 序号\(item.seq)").font(.caption)
                            Text("原任务：" + item.taskId).font(.caption.monospaced()).textSelection(.enabled)
                            Text("原结果摘要：" + item.contentSha256).font(.caption.monospaced()).textSelection(.enabled)
                        }.frame(maxWidth: .infinity, alignment: .leading)
                        Divider()
                    }
                }
                if let error { Text(error).font(.caption).foregroundStyle(.orange).textSelection(.enabled) }
            }.padding(.top, 8)
        }
        .onChange(of: store.controlGeneration) { _, _ in page = nil; receivedAt = nil; error = nil }
        .onChange(of: store.capabilities?.identity) { _, _ in page = nil; receivedAt = nil; error = nil }
        .onChange(of: store.capabilities?.role) { _, _ in page = nil; receivedAt = nil; error = nil }
    }

    private func load(before: Int?) async {
        guard !loading, permitted else { return }
        let generation = store.controlGeneration
        loading = true; defer { loading = false }
        do {
            let node = try store.management().node
            guard let identity = store.capabilities?.identity else { throw ValidationError("诊断审计认证身份未载入") }
            func current() throws {
                guard generation == store.controlGeneration, try store.management().node == node,
                      store.capabilities?.identity == identity, permitted else { throw ValidationError("原诊断审计连接或身份已变化，请重新读取") }
            }
            let client = ManagementClient(node: node)
            let caps: ControllerCapabilities = try await client.call("system.capabilities")
            try current()
            guard caps.identity == identity, caps.canReadDiagnosticAccessAudit else { throw ValidationError("协调端当前身份未提供诊断访问审计") }
            var params: [String: RPCValue] = ["limit": .int(20)]
            if let before { params["before"] = .int(before) }
            let result: DiagnosticAccessPage = try await client.call("diagnostics.access.list", params)
            try result.validate(limit: 20, before: before)
            let after: ControllerCapabilities = try await client.call("system.capabilities")
            try current()
            guard after.identity == identity, after.canReadDiagnosticAccessAudit else { throw ValidationError("读取期间诊断访问审计权限已变化") }
            page = result; receivedAt = Date(); error = nil
        } catch {
            if generation == store.controlGeneration { self.error = "诊断访问记录未完成读取：" + error.localizedDescription }
        }
    }
}
