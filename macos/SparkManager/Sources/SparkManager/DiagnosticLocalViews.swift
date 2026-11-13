import SwiftUI
import SparkCore

private typealias DiagnosticLocalViewState<Value> = SwiftUI.State<Value>

struct DiagnosticLocalHistoryView: View {
    @EnvironmentObject var store: AppStore
    @DiagnosticLocalViewState private var ledger: DiagnosticLocalAuditLedger?
    @DiagnosticLocalViewState private var receivedAt: Date?
    @DiagnosticLocalViewState private var loading = false
    @DiagnosticLocalViewState private var offset = 0
    @DiagnosticLocalViewState private var error: String?
    private var scope: String? {
        guard let identity = store.capabilities?.identity, let node = try? store.management().node else { return nil }
        return try? DiagnosticLocalReference.scope(controller: node, identity: identity)
    }
    var body: some View {
        DisclosureGroup("本机预览与导出记录") {
            VStack(alignment: .leading, spacing: 10) {
                Text("记录本应用生成诊断预览、准备导出及文件写入结果；仅保存原任务和筛选包摘要，不保存目标路径或诊断正文。这里不能证明文件后来被谁打开或复制。").font(.caption).foregroundStyle(.secondary)
                Button("读取本机记录") { Task { await load() } }.disabled(loading || scope == nil || store.diagnosticAudit == nil)
                if loading { ProgressView().controlSize(.small) }
                if let storage = store.diagnosticAuditError { Text("本机记录存储未打开：" + storage).font(.caption).foregroundStyle(.orange) }
                if scope == nil { Text("原管理连接或认证身份尚未载入，未读取本机记录。").font(.caption).foregroundStyle(.secondary) }
                if let ledger, ledger.scopeKey == scope {
                    let rows = Array(ledger.entries.reversed()), pending = Set(ledger.unconfirmedExports.map(\.id))
                    let start = min(offset, max(0, (rows.count - 1) / 20 * 20))
                    if let receivedAt { Text("当前读取于 " + receivedAt.formatted(date: .numeric, time: .standard) + " · \(rows.count)条").font(.caption).foregroundStyle(.secondary) }
                    if rows.isEmpty { Text("本次读取没有本机预览或导出记录。").font(.caption) }
                    ForEach(Array(rows.dropFirst(start).prefix(20))) { entry in
                        VStack(alignment: .leading, spacing: 4) {
                            Text(entry.operation.title + " · " + Date(timeIntervalSince1970: entry.at).formatted(date: .numeric, time: .standard)).font(.callout)
                            if pending.contains(entry.id) { Text("结果未确认，不自动补写文件。").font(.caption).foregroundStyle(.orange) }
                            Text("原任务：" + entry.taskId + " · 序号\(entry.seq)").font(.caption.monospaced()).textSelection(.enabled)
                            Text("包摘要：" + entry.packageSha256).font(.caption.monospaced()).textSelection(.enabled)
                            if let id = entry.exportId { Text("导出引用：" + id).font(.caption.monospaced()).textSelection(.enabled) }
                        }
                        Divider()
                    }
                    if rows.count > 20 {
                        HStack {
                            Button("上一页") { offset = max(0, start - 20) }.disabled(start == 0)
                            Text("第\(start / 20 + 1)页").font(.caption)
                            Button("下一页") { offset = start + 20 }.disabled(start + 20 >= rows.count)
                        }
                    }
                }
                if let error { Text(error).font(.caption).foregroundStyle(.orange).textSelection(.enabled) }
            }.padding(.top, 8)
        }.onChange(of: scope) { _, _ in ledger = nil; receivedAt = nil; offset = 0; error = nil }
    }
    private func load() async {
        guard !loading, let scope, let audit = store.diagnosticAudit else { return }
        loading = true; defer { loading = false }
        let started = await store.performDiagnosticWork {
            do {
                let result = try await Task.detached(priority: .utility) { try audit.load(scopeKey: scope) }.value
                try Task.checkCancellation()
                guard self.scope == scope else { throw ValidationError("原本机诊断范围已变化") }
                ledger = result; receivedAt = Date(); offset = 0; error = result == nil ? "本次没有找到原范围的本机记录文件。" : nil
            } catch is CancellationError {}
            catch { if self.scope == scope { self.error = "本机访问记录未完成读取：" + error.localizedDescription } }
        }
        if !started { error = "本机记录读取尚未受理：另一诊断操作正在进行或应用正在退出。" }
    }
}
