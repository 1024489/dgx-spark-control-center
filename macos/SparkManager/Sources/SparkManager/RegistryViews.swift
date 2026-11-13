import SwiftUI
import SparkCore

private typealias RegistryState<Value> = SwiftUI.State<Value>

struct RegistryEditorContext: Identifiable {
    let id = UUID()
    let controller: NodeConnection
    let generation: UUID
}
private enum RegistryPanel: Identifiable {
    case node(String?), service(String?), review
    var id: String { switch self { case .node(let id): return "node:"+(id ?? "new"); case .service(let id): return "service:"+(id ?? "new"); case .review: return "review" } }
}

struct RegistryEditorView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let context: RegistryEditorContext
    @RegistryState private var original: RegistryDraft?
    @RegistryState private var draft = RegistryDraft()
    @RegistryState private var panel: RegistryPanel?
    @RegistryState private var error: String?
    @RegistryState private var loading = false
    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("编辑登记目录").font(.title2.bold())
            Text("节点、服务和预算是配置声明，运行状态仍以实际采样为准。更新目录会使引用旧目录的模式和配方需要重新核对。").foregroundStyle(.secondary)
            if loading { ProgressView("正在读取确切目录修订…") }
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            if original != nil {
                Text("当前修订\(draft.revision) · \(draft.nodes.count)节点 · \(draft.services.count)服务").font(.callout)
                ScrollView {
                    VStack(alignment: .leading, spacing: 16) {
                        HStack { Text("节点").font(.headline); Spacer(); Button("添加节点") { panel = .node(nil) } }
                        ForEach(draft.nodes.keys.sorted(), id: \.self) { id in
                            if let node = draft.nodes[id] {
                                HStack {
                                    VStack(alignment: .leading) { Text(node.label); Text(id+" · "+node.role+" · 预留\(node.reservedMemoryGib.formatted()) GiB").font(.caption).foregroundStyle(.secondary) }
                                    Spacer(); Button("编辑") { panel = .node(id) }
                                    Button("移除", role: .destructive) { draft.nodes.removeValue(forKey: id) }
                                        .disabled(draft.services.values.contains(where: { $0.members[id] != nil }))
                                }
                            }
                        }
                        Divider()
                        HStack { Text("服务").font(.headline); Spacer(); Button("添加服务") { panel = .service(nil) }.disabled(!draft.nodes.values.contains(where: { $0.role == "spark" })) }
                        ForEach(draft.services.keys.sorted(), id: \.self) { id in
                            if let service = draft.services[id] {
                                HStack {
                                    VStack(alignment: .leading) { Text(service.label); Text(id+" · "+service.driver+" · "+service.members.keys.sorted().joined(separator: "、")).font(.caption).foregroundStyle(.secondary) }
                                    if service.isProtected { Image(systemName: "lock.shield").help("受保护服务") }
                                    Spacer(); Button("编辑") { panel = .service(id) }
                                    Button("移除", role: .destructive) { draft.services.removeValue(forKey: id) }
                                        .disabled(draft.services.values.contains(where: { $0.dependsOn.contains(id) }))
                                }
                            }
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading)
                }
            }
            HStack {
                Button("取消") { dismiss() }.keyboardShortcut(.cancelAction)
                if original == nil && !loading { Button("重新读取") { Task { await load() } } }
                Spacer()
                Button("检查并保存…") {
                    do { _ = try draft.parameters(); error = nil; panel = .review }
                    catch { self.error = error.localizedDescription }
                }.disabled(original == nil || loading || context.generation != store.controlGeneration || store.capabilities?.allowsConfiguration(.registrySave) != true)
            }
        }.padding(24).frame(width: 820, height: 650)
        .task { await load() }
        .sheet(item: $panel) { item in
            switch item {
            case .node(let id): RegistryNodeEditor(draft: draft, editingID: id) { key, value in draft.nodes[key] = value }
            case .service(let id): RegistryServiceEditor(draft: draft, editingID: id) { key, value in draft.services[key] = value }
            case .review: if let original { RegistryReviewView(context: context, original: original, draft: draft) { dismiss() }.environmentObject(store) }
            }
        }
    }
    @MainActor private func load() async {
        guard context.generation == store.controlGeneration else { error = "连接已变化，请关闭后重新读取"; return }
        loading = true; defer { loading = false }
        do {
            let snapshot: RegistrySnapshot = try await ManagementClient(node: context.controller).call("registry.get")
            guard context.generation == store.controlGeneration, !Task.isCancelled else { return }
            let value = try RegistryDraft(snapshot: snapshot)
            original = value; draft = value; error = nil
        } catch { if context.generation == store.controlGeneration { self.error = error.localizedDescription } }
    }
}

private struct RegistryNodeEditor: View {
    @Environment(\.dismiss) private var dismiss
    let draft: RegistryDraft
    let editingID: String?
    let save: (String, RegistryNodeSpec) -> Void
    @RegistryState private var identifier = ""
    @RegistryState private var label = ""
    @RegistryState private var role = "spark"
    @RegistryState private var reserved = "0"
    @RegistryState private var error: String?
    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text(editingID == nil ? "添加目录节点" : "编辑目录节点").font(.title2.bold())
            Form {
                TextField("节点ID", text: $identifier).disabled(editingID != nil)
                TextField("显示名称", text: $label)
                Picker("角色", selection: $role) { Text("Spark资源节点").tag("spark"); Text("集成节点").tag("integration"); Text("保护节点").tag("guard") }
                TextField("预留内存（GiB）", text: $reserved)
            }
            Text("节点ID须与远端采集和控制组件的登记ID一致；这里不会创建SSH连接或部署组件。").font(.caption).foregroundStyle(.secondary)
            if let error { Text(error).foregroundStyle(.orange) }
            HStack { Spacer(); Button("取消") { dismiss() }; Button("保留到草稿") {
                do {
                    let number = try RegistryDraft.parseBudget(reserved)
                    guard editingID != nil || draft.nodes[identifier] == nil else { throw ValidationError("节点ID已存在") }
                    let value = RegistryNodeSpec(label: label, role: role, reservedMemoryGib: number)
                    var proposed = draft; proposed.nodes[identifier] = value; try proposed.validate()
                    save(identifier, value); dismiss()
                } catch { self.error = error.localizedDescription }
            }.keyboardShortcut(.defaultAction) }
        }.padding(24).frame(width: 560)
        .onAppear { identifier = editingID ?? ""; if let node = editingID.flatMap({ draft.nodes[$0] }) { label = node.label; role = node.role; reserved = String(node.reservedMemoryGib) } }
    }
}

private struct RegistryMemberRow: Identifiable {
    let id = UUID()
    var node: String
    var binding: String
    var kind: String
    var amount: String
}
private struct RegistryClaimRow: Identifiable { let id = UUID(); var key: String; var value: String }

private struct RegistryServiceEditor: View {
    @Environment(\.dismiss) private var dismiss
    let draft: RegistryDraft
    let editingID: String?
    let save: (String, RegistryServiceSpec) -> Void
    @RegistryState private var identifier = ""
    @RegistryState private var label = ""
    @RegistryState private var primary = ""
    @RegistryState private var driver = "observe"
    @RegistryState private var members: [RegistryMemberRow] = []
    @RegistryState private var dependencies: [String] = []
    @RegistryState private var claims: [RegistryClaimRow] = []
    @RegistryState private var actions: [String] = []
    @RegistryState private var protected = false
    @RegistryState private var error: String?
    private var nodeIDs: [String] { draft.nodes.keys.filter { draft.nodes[$0]?.role == "spark" }.sorted() }
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text(editingID == nil ? "添加受管服务" : "编辑受管服务").font(.title2.bold())
            ScrollView {
                Form {
                    TextField("服务ID", text: $identifier).disabled(editingID != nil)
                    TextField("显示名称", text: $label)
                    Picker("适配器", selection: $driver) { Text("推理引擎").tag("legacy_engine"); Text("视频入口").tag("legacy_video"); Text("业务路由").tag("legacy_route"); Text("仅观察").tag("observe") }
                    Picker("主节点", selection: $primary) { Text("请选择参与节点").tag(""); ForEach(nodeIDs, id: \.self) { Text(draft.nodes[$0]?.label ?? $0).tag($0) } }
                    Toggle("受保护，模式不能停止", isOn: $protected)
                }
                VStack(alignment: .leading, spacing: 10) {
                    HStack { Text("参与节点与预算").font(.headline); Spacer(); Button("添加参与者") { members.append(RegistryMemberRow(node: nodeIDs.first ?? "", binding: "", kind: "gib", amount: "0")) } }
                    ForEach($members) { $member in
                        HStack {
                            Picker("节点", selection: $member.node) { ForEach(nodeIDs, id: \.self) { Text($0).tag($0) } }.labelsHidden().frame(width: 100)
                            TextField("节点已登记的资产绑定名", text: $member.binding)
                            Picker("预算方式", selection: $member.kind) { Text("GiB").tag("gib"); Text("容量比例").tag("fraction"); Text("独占可用").tag("exclusive") }.labelsHidden().frame(width: 110)
                            if member.kind != "exclusive" { TextField(member.kind == "fraction" ? "0至1" : "GiB", text: $member.amount).frame(width: 70) }
                            Button { members.removeAll { $0.id == member.id } } label: { Image(systemName: "minus.circle") }.help("移除参与者")
                        }
                    }
                    Text("预算是配置估计，不是实时占用。绑定名由远端组件提供，保存声明不等于该资产可部署。").font(.caption).foregroundStyle(.secondary)
                    Text("依赖服务").font(.headline)
                    ForEach(draft.services.keys.filter { $0 != identifier }.sorted(), id: \.self) { id in
                        Toggle(draft.services[id]?.label ?? id, isOn: selection(id, values: $dependencies))
                    }
                    HStack { Text("可管理动作").font(.headline); Toggle("启动", isOn: selection("start", values: $actions)); Toggle("停止", isOn: selection("stop", values: $actions)) }
                    HStack { Text("共享资源声明").font(.headline); Spacer(); Button("添加声明") { claims.append(RegistryClaimRow(key: "", value: "")) } }
                    ForEach($claims) { $claim in HStack { TextField("资源ID", text: $claim.key); TextField("兼容配置ID", text: $claim.value); Button { claims.removeAll { $0.id == claim.id } } label: { Image(systemName: "minus.circle") }.help("移除声明") } }
                }.padding(.top, 12)
            }
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            HStack { Spacer(); Button("取消") { dismiss() }; Button("保留到草稿") { commit() }.keyboardShortcut(.defaultAction) }
        }.padding(24).frame(width: 760, height: 650)
        .onAppear {
            identifier = editingID ?? ""
            if let service = editingID.flatMap({ draft.services[$0] }) {
                label = service.label; primary = service.node; driver = service.driver; protected = service.isProtected; dependencies = service.dependsOn; actions = service.actions
                members = service.members.keys.sorted().map { id in let allocation = service.allocations[id]!; return RegistryMemberRow(node: id, binding: service.members[id]!, kind: allocation.kind, amount: allocation.amount.map { String($0) } ?? "") }
                claims = service.claims.keys.sorted().map { RegistryClaimRow(key: $0, value: service.claims[$0]!) }
            }
        }
    }
    private func selection(_ value: String, values: Binding<[String]>) -> Binding<Bool> {
        Binding(get: { values.wrappedValue.contains(value) }, set: { enabled in if enabled { if !values.wrappedValue.contains(value) { values.wrappedValue.append(value) } } else { values.wrappedValue.removeAll { $0 == value } } })
    }
    private func commit() {
        do {
            guard Set(members.map(\.node)).count == members.count, Set(claims.map(\.key)).count == claims.count, editingID != nil || draft.services[identifier] == nil else { throw ValidationError("节点、共享资源或服务ID重复") }
            var bindings: [String: String] = [:], allocations: [String: RegistryReservation] = [:]
            for member in members {
                bindings[member.node] = member.binding
                if member.kind == "exclusive" { allocations[member.node] = .exclusive }
                else {
                    let amount = try RegistryDraft.parseBudget(member.amount)
                    allocations[member.node] = member.kind == "fraction" ? .fraction(amount) : .gib(amount)
                }
            }
            let value = RegistryServiceSpec(label: label, node: primary, driver: driver, members: bindings, allocations: allocations, dependsOn: dependencies, isProtected: protected,
                claims: Dictionary(uniqueKeysWithValues: claims.map { ($0.key, $0.value) }), actions: actions)
            var proposed = draft; proposed.services[identifier] = value; try proposed.validate()
            save(identifier, value); dismiss()
        } catch { self.error = error.localizedDescription }
    }
}

private struct RegistryReviewView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let context: RegistryEditorContext
    let original: RegistryDraft
    let draft: RegistryDraft
    let saved: () -> Void
    @RegistryState private var error: String?
    private var pendingWork: Bool { store.tasks.contains { !["succeeded", "failed", "cancelled", "rolled_back"].contains($0.status) } }
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("确认登记目录修订\(draft.revision+1)").font(.title2.bold())
            Text("引用旧目录的模式和配方需要重新核对，保存不启停设备或服务。").foregroundStyle(.secondary)
            ScrollView { RegistryChangesView(changes: draft.changes(from: original)) }
            if pendingWork { Text("当前已加载任务中存在待执行或待核查项，暂不能保存目录。服务端还会在事务内核对全部任务。").foregroundStyle(.orange) }
            SubmissionRecoveryView().environmentObject(store)
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            HStack {
                Button("返回编辑") { dismiss() }.disabled(store.submissionInFlight)
                Spacer()
                Button("确认保存目录") { Task {
                    error = nil
                    let result = await store.saveRegistry(draft, controller: context.controller, generation: context.generation)
                    if result.accepted { saved() }
                    else { error = result.notice }
                } }.disabled(draft.changes(from: original).isEmpty || pendingWork || store.pendingSubmission != nil || store.submissionInFlight || store.capabilities?.allowsConfiguration(.registrySave) != true || store.controlGeneration != context.generation)
            }
        }.padding(24).frame(width: 880, height: 640)
    }
}

private struct RegistryChangesView: View {
    let changes: [RegistryChange]
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            if changes.isEmpty { Text("目录正文没有变化。").foregroundStyle(.secondary) }
            ForEach(changes) { change in
                VStack(alignment: .leading, spacing: 6) {
                    Text(change.id).font(.caption.monospaced()).foregroundStyle(.secondary)
                    HStack(alignment: .top) { Text(value(change.before)).frame(maxWidth: .infinity, alignment: .leading); Image(systemName: "arrow.right"); Text(value(change.after)).frame(maxWidth: .infinity, alignment: .leading) }
                }.padding(10).background(.quaternary.opacity(0.3), in: RoundedRectangle(cornerRadius: 8))
            }
        }.textSelection(.enabled)
    }
    private func value(_ value: RPCValue?) -> String {
        guard let value else { return "未登记" }
        let encoder = JSONEncoder(); encoder.outputFormatting = [.prettyPrinted,.sortedKeys,.withoutEscapingSlashes]
        return (try? encoder.encode(value)).map { String(decoding: $0, as: UTF8.self) } ?? "无法显示"
    }
}

struct RegistryResultView: View {
    let outcome: RegistryConfigurationOutcome
    var body: some View {
        GroupBox("登记目录结果") {
            VStack(alignment: .leading, spacing: 9) {
                Text("目录修订\(outcome.after.revision)已保存").font(.headline)
                Text("\(outcome.after.nodes.count)节点 · \(outcome.after.services.count)服务")
                Text("引用旧目录的模式和配方需重新核对，设备运行未变。").font(.callout).foregroundStyle(.secondary)
                DisclosureGroup("配置差异") { RegistryChangesView(changes: outcome.after.changes(from: outcome.before ?? RegistryDraft())) }
            }.frame(maxWidth: .infinity, alignment: .leading).padding(8)
        }
    }
}
