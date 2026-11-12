import SwiftUI
import AppKit
import SparkCore

private typealias ConnectionViewState<Value> = SwiftUI.State<Value>

private struct ProbeInput: Identifiable {
    let id = UUID()
    var name: String
    var port: String
    var path: String
    init(_ value: Probe = Probe(name: "", port: 8000, path: "/health")) {
        name = value.name; port = String(value.port); path = value.path
    }
}

private struct ConnectionTestResult {
    let node: NodeConnection
    let passed: Bool
    let message: String
}

struct ConnectionEditor: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) var dismiss
    let editing: NodeConnection?
    @ConnectionViewState private var draft: NodeConnection
    @ConnectionViewState private var port: String
    @ConnectionViewState private var probes: [ProbeInput]
    @ConnectionViewState private var groupName: String
    @ConnectionViewState private var error: String?
    @ConnectionViewState private var testing = false
    @ConnectionViewState private var testResult: ConnectionTestResult?
    @ConnectionViewState private var testSession = UUID()

    init(editing: NodeConnection? = nil) {
        self.editing = editing
        let value = editing ?? NodeConnection(id: UUID().uuidString, label: "", host: "", user: "")
        _draft = ConnectionViewState(initialValue: value)
        _port = ConnectionViewState(initialValue: String(value.sshPort))
        _probes = ConnectionViewState(initialValue: value.probes.map(ProbeInput.init))
        _groupName = ConnectionViewState(initialValue: value.group ?? "")
    }

    private func connection() throws -> NodeConnection {
        var value = draft
        value.sshPort = Int(port) ?? 0
        value.probes = probes.map { Probe(name: $0.name, port: Int($0.port) ?? 0, path: $0.path) }
        let group = groupName.trimmingCharacters(in: .whitespacesAndNewlines)
        value.group = group.isEmpty ? nil : group
        try value.validate()
        return value
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text(editing == nil ? "添加设备" : "编辑设备连接").font(.title2.bold()).accessibilityAddTraits(.isHeader)
            Text("保存连接参数和密钥文件位置；远端模型与服务按当前状态继续运行。").font(.callout).foregroundStyle(.secondary)
            ScrollView {
                Form {
                    Section("SSH连接") {
                        TextField("显示名称", text: $draft.label)
                        HStack {
                            TextField("设备分组（可选）", text: $groupName)
                            Menu("已有分组") {
                                Button("不分组") { groupName = "" }
                                ForEach(store.config.groups, id: \.self) { group in Button(group) { groupName = group } }
                            }.fixedSize()
                        }
                        TextField("IP或主机名", text: $draft.host)
                        TextField("SSH用户", text: $draft.user)
                        TextField("SSH别名（可选）", text: $draft.sshAlias)
                        TextField("SSH端口", text: $port)
                        TextField("SSH配置文件（可选）", text: Binding(get: { draft.sshConfigFile ?? "" }, set: { draft.sshConfigFile = $0.isEmpty ? nil : $0 }))
                        Text("指定文件时沿用该文件的SSH设置；留空使用系统和用户默认配置。").font(.caption).foregroundStyle(.secondary)
                        HStack {
                            TextField("私钥文件位置（可选）", text: $draft.identityFile)
                            Button("选择文件…") { selectIdentity() }
                        }
                        Text("留空时使用系统SSH配置。选择文件仅保存引用，私钥不复制到应用。").font(.caption).foregroundStyle(.secondary)
                    }
                    Section("只读采样") {
                        TextField("远端Python", text: $draft.python)
                        TextField("磁盘采样路径", text: $draft.diskPath)
                    }
                    Section("业务GET探针") {
                        Text("可选，最多8项；仅查询远端本机的 /health 或 /metrics。").font(.caption).foregroundStyle(.secondary)
                        ForEach($probes) { $probe in
                            HStack {
                                TextField("名称", text: $probe.name).accessibilityLabel("探针名称")
                                TextField("端口", text: $probe.port).frame(width: 72).accessibilityLabel("探针端口")
                                Picker("路径", selection: $probe.path) { Text("/health").tag("/health"); Text("/metrics").tag("/metrics") }.labelsHidden().frame(width: 125)
                                Button { probes.removeAll { $0.id == probe.id } } label: { Image(systemName: "minus.circle") }.help("移除此探针").accessibilityLabel("移除探针“" + probe.name + "”")
                            }
                        }
                        Button("添加探针") { probes.append(ProbeInput()) }.disabled(probes.count >= 8)
                    }
                }.formStyle(.grouped)
            }
            Text("测试使用系统已信任的主机指纹；未信任或指纹变化时会停止连接，请先核对远端身份。").font(.caption).foregroundStyle(.secondary)
            if testing { ProgressView("正在进行SSH主机校验和只读采样…").controlSize(.small) }
            if let result = testResult {
                if (try? connection()) == result.node {
                    Text(result.message).font(.callout).foregroundStyle(result.passed ? .green : .orange).textSelection(.enabled)
                } else { Text("配置已修改，需要重新测试连接。").font(.callout).foregroundStyle(.secondary) }
            }
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            HStack {
                Button("测试连接") { Task { await testConnection() } }.disabled(testing)
                Spacer()
                Button("取消") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("保存登记") {
                    do {
                        let value = try connection()
                        try store.save(store.config.upsertingNode(value, replacing: editing))
                        dismiss()
                    } catch { self.error = error.localizedDescription }
                }.disabled(store.submissionInFlight).keyboardShortcut(.defaultAction)
            }
        }.padding(24).frame(width: 640, height: 680)
        .onDisappear { testSession = UUID() }
    }

    private func selectIdentity() {
        let panel = NSOpenPanel(); panel.canChooseDirectories = false; panel.allowsMultipleSelection = false
        panel.message = "选择现有私钥文件，应用只保存文件位置。"
        if panel.runModal() == .OK, let url = panel.url { draft.identityFile = url.path }
    }

    @MainActor
    private func testConnection() async {
        guard !testing else { return }
        let target: NodeConnection
        do { target = try connection() }
        catch { self.error = error.localizedDescription; return }
        let session = testSession
        testing = true; error = nil; testResult = nil
        defer { testing = false }
        do {
            guard let url = Bundle.main.url(forResource: "readonly_probe", withExtension: "py") else { throw ValidationError("应用缺少只读探针资源，请重新安装构建包") }
            let sample = try await ReadOnlySampler.sample(node: target, program: String(contentsOf: url, encoding: .utf8))
            guard session == testSession else { return }
            let diagnostic = ConnectionDiagnostic(sample: sample, probes: target.probes)
            testResult = ConnectionTestResult(node: target, passed: !diagnostic.hasWarnings, message: diagnostic.message)
        } catch {
            guard session == testSession else { return }
            testResult = ConnectionTestResult(node: target, passed: false, message: "连接测试未通过：" + error.localizedDescription)
        }
    }
}
