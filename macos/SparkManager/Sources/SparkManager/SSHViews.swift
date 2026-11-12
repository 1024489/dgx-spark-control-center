import SwiftUI
import AppKit
import SparkCore

private typealias SSHViewState<Value> = SwiftUI.State<Value>

private struct SSHImportCandidate: Identifiable {
    let id: String
    let node: NodeConnection?
    let problem: String?
}

struct SSHImportView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) var dismiss
    @SSHViewState private var snapshot: SSHConfiguration?
    @SSHViewState private var candidates: [SSHImportCandidate] = []
    @SSHViewState private var selected = Set<String>()
    @SSHViewState private var group = ""
    @SSHViewState private var loading = false
    @SSHViewState private var saving = false
    @SSHViewState private var error: String?
    @SSHViewState private var session = UUID()

    private func existing(_ node: NodeConnection) -> Bool {
        store.config.nodes.contains { $0.host.lowercased() == node.host.lowercased() && $0.sshPort == node.sshPort }
    }
    private var importable: [SSHImportCandidate] { candidates.filter { candidate in candidate.node.map { !existing($0) } ?? false } }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("从SSH配置导入").font(.title2.bold()).accessibilityAddTraits(.isHeader)
            Text("读取具体Host别名及Include引用，先预览再选择。导入只添加本机登记，协调节点在连接设置中选择。").foregroundStyle(.secondary)
            HStack {
                Button("读取默认SSH配置") { Task { await load(FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".ssh/config")) } }
                Button("选择配置文件…") { chooseFile() }
                Spacer()
            }.disabled(loading || saving)
            if let snapshot { Text("来源：" + snapshot.file.path).font(.caption).textSelection(.enabled) }
            TextField("导入到分组（可选）", text: $group).disabled(saving)
            Text("同一主机与端口只选择一个别名；选择全部时采用列表中的首个别名。").font(.caption).foregroundStyle(.secondary)
            if loading { ProgressView("正在读取连接配置…") }
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    ForEach(candidates) { candidate in candidateRow(candidate) }
                    if let snapshot {
                        ForEach(snapshot.notices, id: \.self) { Text($0).font(.caption).foregroundStyle(.orange) }
                        if candidates.isEmpty { Text("未发现可选的具体Host别名；通配规则作为连接默认值保留。").foregroundStyle(.secondary) }
                    }
                }
            }.frame(minHeight: 180)
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            HStack {
                Button("选择全部可导入设备") { selected = SSHImportSelection.all(importable.compactMap(\.node)) }.disabled(loading || saving || importable.isEmpty)
                Spacer()
                Button("取消") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("导入所选登记") { save() }.disabled(loading || saving || selected.isEmpty || store.submissionInFlight).keyboardShortcut(.defaultAction)
            }
        }.padding(24).frame(width: 680, height: 570)
        .onDisappear { session = UUID() }
        .onChange(of: store.config.nodes) { _, _ in selected.formIntersection(Set(importable.compactMap { $0.node?.id })) }
    }

    private func candidateRow(_ candidate: SSHImportCandidate) -> some View {
        Toggle(isOn: Binding(get: { candidate.node.map { selected.contains($0.id) } ?? false }, set: { value in
            guard let node = candidate.node else { return }
            if value { selected = SSHImportSelection.selecting(node, among: candidates.compactMap(\.node), selected: selected) }
            else { selected.remove(node.id) }
        })) {
            VStack(alignment: .leading, spacing: 4) {
                Text(candidate.id).font(.headline)
                if let node = candidate.node {
                    Text("\(node.user)@\(node.host):\(node.sshPort)" + (existing(node) ? " · 已登记" : "")).font(.caption).foregroundStyle(.secondary)
                    Text(node.sshConfigFile == nil ? "沿用用户和系统默认SSH配置" : "连接时引用所选SSH文件").font(.caption).foregroundStyle(.secondary)
                }
                if let problem = candidate.problem { Text(problem).font(.caption).foregroundStyle(.orange) }
            }
        }.disabled(loading || saving || candidate.node == nil || candidate.node.map(existing) == true)
    }

    private func chooseFile() {
        let panel = NSOpenPanel(); panel.canChooseDirectories = false; panel.allowsMultipleSelection = false; panel.showsHiddenFiles = true
        panel.directoryURL = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".ssh")
        if panel.runModal() == .OK, let file = panel.url { Task { await load(file) } }
    }

    @MainActor private func load(_ file: URL) async {
        guard !loading, !saving else { return }
        let request = UUID(); session = request; loading = true; error = nil; snapshot = nil; candidates = []; selected = []
        defer { loading = false }
        do {
            let result = try await Task.detached(priority: .userInitiated) {
                let home = FileManager.default.homeDirectoryForCurrentUser
                let system = file.standardizedFileURL == home.appendingPathComponent(".ssh/config").standardizedFileURL ? URL(fileURLWithPath: "/etc/ssh/ssh_config") : nil
                let value = try SSHConfiguration.read(file, systemDefaults: system)
                let rows = value.aliases.map { alias -> SSHImportCandidate in
                    do { return SSHImportCandidate(id: alias, node: try value.resolve(alias).connection(), problem: nil) }
                    catch { return SSHImportCandidate(id: alias, node: nil, problem: error.localizedDescription) }
                }
                try value.validateUnchanged()
                return (value, rows)
            }.value
            guard session == request else { return }
            snapshot = result.0; candidates = result.1
        } catch { if session == request { self.error = error.localizedDescription } }
    }

    private func save() {
        guard !saving, !loading, let snapshot, !selected.isEmpty else { return }
        saving = true; error = nil
        do {
            try snapshot.validateUnchanged()
            var proposed = store.config
            let name = group.trimmingCharacters(in: .whitespacesAndNewlines)
            for candidate in candidates where candidate.node.map({ selected.contains($0.id) }) ?? false {
                guard var node = candidate.node, !existing(node) else { throw ValidationError("所选设备已登记或来源不完整，请重新选择") }
                node.group = name.isEmpty ? nil : name
                proposed = try proposed.upsertingNode(node)
            }
            try store.save(proposed)
            dismiss()
        } catch { saving = false; self.error = error.localizedDescription }
    }
}

struct HostFingerprintView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) var dismiss
    let node: NodeConnection
    @SSHViewState private var report: KnownHostReport?
    @SSHViewState private var error: String?
    @SSHViewState private var loading = false
    @SSHViewState private var receivedAt: Date?
    @SSHViewState private var session = UUID()
    private var current: Bool { store.config.nodes.first(where: { $0.id == node.id }) == node }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("本机保存的主机指纹").font(.title2.bold()).accessibilityAddTraits(.isHeader)
            Text("\(node.label) · \(node.user)@\(node.host):\(node.sshPort)")
            Text("请与设备管理员通过可信渠道提供的SHA256指纹核对。这里读取本地文件记录；实际连接继续由SSH严格校验。").font(.callout).foregroundStyle(.secondary)
            if loading { ProgressView("正在查询本机指纹库…") }
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    if let report {
                        Text("定位名称：" + report.target).font(.caption).textSelection(.enabled)
                        if report.keys.isEmpty { Text("本机未找到可用的文件指纹记录。首次连接请使用SSH的主机信任流程完成核对。").foregroundStyle(.secondary) }
                        ForEach(report.keys) { key in
                            VStack(alignment: .leading, spacing: 5) {
                                Text(kindLabel(key.kind) + " · " + key.algorithm).font(.headline).foregroundStyle(key.kind == .revoked ? .red : .primary)
                                Text(key.fingerprint).font(.system(.callout, design: .monospaced)).textSelection(.enabled)
                                Text("适用查询：" + key.lookupTarget).font(.caption).foregroundStyle(.secondary)
                                Text(key.sourceFile + " · 第\(key.line)行").font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                            }.frame(maxWidth: .infinity, alignment: .leading).padding(12).background(.quaternary, in: RoundedRectangle(cornerRadius: 8))
                        }
                        ForEach(report.notices, id: \.self) { Text($0).font(.caption).foregroundStyle(.orange) }
                    }
                }
            }.frame(minHeight: 180)
            if let receivedAt { Text("读取时间：" + receivedAt.formatted(date: .omitted, time: .standard)).font(.caption).foregroundStyle(.secondary) }
            if !current { Text("设备连接已变化，请关闭后重新打开指纹页。").foregroundStyle(.orange) }
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            HStack { Button("重新查询") { Task { await load() } }.disabled(loading || !current); Spacer(); Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction) }
        }.padding(24).frame(width: 700, height: 590)
        .task { await load() }
        .onDisappear { session = UUID() }
    }

    private func kindLabel(_ kind: KnownHostKey.Kind) -> String {
        switch kind { case .host: return "主机文件记录"; case .revoked: return "已吊销记录"; case .certificateAuthority: return "主机证书的CA记录" }
    }

    @MainActor private func load() async {
        guard !loading, current else { return }
        let request = session, target = node; loading = true; report = nil; receivedAt = nil; error = nil
        defer { loading = false }
        do {
            let value = try await Task.detached(priority: .userInitiated) {
                let home = FileManager.default.homeDirectoryForCurrentUser
                let source = target.sshConfigFile.map { URL(fileURLWithPath: ($0 as NSString).expandingTildeInPath) } ?? home.appendingPathComponent(".ssh/config")
                let system = target.sshConfigFile == nil ? URL(fileURLWithPath: "/etc/ssh/ssh_config") : nil
                let config = try SSHConfiguration.read(source, systemDefaults: system)
                let result = try KnownHostInspector.inspect(config.hostKeyLookup(for: target))
                try config.validateUnchanged()
                return result
            }.value
            guard request == session, current else { return }
            report = value; receivedAt = Date()
        } catch { if request == session, current { self.error = error.localizedDescription } }
    }
}
