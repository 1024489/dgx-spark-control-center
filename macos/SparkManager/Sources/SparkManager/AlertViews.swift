import SwiftUI
import SparkCore

private typealias AlertViewState<Value> = SwiftUI.State<Value>

private func alertDate(_ value: Double?) -> String {
    value.map { Date(timeIntervalSince1970: $0).formatted(date: .numeric, time: .standard) } ?? "未记录"
}
private func alertValue(_ value: RPCValue?) -> String {
    guard let value else { return "未设置" }
    switch value {
    case .string(let text): return text
    case .int(let number): return String(number)
    case .number(let number): return String(number)
    case .bool(let enabled): return enabled ? "启用" : "停用"
    case .null: return "无"
    default: return "结构化配置"
    }
}
private func alertStatus(_ value: String) -> String {
    ["normal":"正常", "disabled":"已停用", "pending":"异常持续计时", "firing":"告警中", "recovering":"恢复持续计时", "unknown":"观察未知",
     "ready":"后台就绪", "starting":"后台启动中", "not_started":"后台未启动", "degraded":"后台异常",
     "recovered":"已恢复", "reconfigured":"规则已调整", "acknowledged":"已确认", "silenced":"已静默", "unsilenced":"已解除静默", "silence_expired":"静默已到期" ][value] ?? value
}
private func alertReason(_ value: String) -> String {
    ["valid":"有效观察", "configured":"尚待观察", "missing":"指标未回报", "stale_or_missing":"观察过期或缺失", "unreachable":"节点采集不可达",
     "catalog_changed":"目录变化，需重新绑定规则", "rule_changed_during_collection":"规则变化，等待下一轮采样", "duplicate":"重复观察，不累计持续时间", "clock_regressed":"服务器时间回退，重新累计", "not_registered":"目标未登记"][value] ?? value
}

private struct AlertEditorContext: Identifiable {
    let id = UUID()
    let rule: AlertRule?
    let catalog: ServiceCatalog
    let controller: NodeConnection
    let generation: UUID
    let identity: String
}
private struct AlertDetailContext: Identifiable {
    var id: String { incident.id }
    let incident: AlertIncident
    let controller: NodeConnection
    let generation: UUID
    let identity: String
}
private struct AlertPreparedAction {
    let action: ManagedOperation
    let payload: [String: RPCValue]
    let reviewedAt = Date()
}

struct AlertConsoleView: View {
    @EnvironmentObject var store: AppStore
    @AlertViewState private var rules: [AlertRule] = []
    @AlertViewState private var states: [AlertState] = []
    @AlertViewState private var incidents: [AlertIncident] = []
    @AlertViewState private var nextBefore: Int?
    @AlertViewState private var cursors: [Int?] = [nil]
    @AlertViewState private var activeOnly = true
    @AlertViewState private var loading = false
    @AlertViewState private var receivedAt: Date?
    @AlertViewState private var error: String?
    @AlertViewState private var editor: AlertEditorContext?
    @AlertViewState private var detail: AlertDetailContext?
    private var currentBefore: Int? { cursors.last ?? nil }
    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            BackupConsoleView()
            DiagnosticConsoleView()
            GroupBox("Mac告警通知") { AlertNotificationSettingsView(controller: store.alertNotifications).padding(8) }
            if store.capabilities == nil {
                Text("尚未连接管理协调节点，请先核对连接和管理状态。").foregroundStyle(.secondary)
            } else if store.capabilities?.alerts != true {
                ContentUnavailableView("当前管理组件未提供告警能力", systemImage: "bell.slash", description: Text("升级并核对支持告警的协调组件后可读取规则和事件。当前没有取得告警数据，不能判断为零告警。设备采样仍可在“设备资源”查看。"))
            } else {
                if let monitor = store.capabilities?.alertMonitor {
                    Label((monitor.alive ? alertStatus(monitor.status) : "告警后台未运行") + " · " + alertDate(monitor.at), systemImage: monitor.alive && monitor.status == "ready" ? "checkmark.circle" : "exclamationmark.triangle")
                    if let message = monitor.message { Text(message).font(.caption).foregroundStyle(.secondary) }
                } else { Text("后台状态尚未回报").foregroundStyle(.secondary) }
                Text("规则由协调服务持续判定；这台Mac退出后，已配置的告警仍可记录。确认、静默和规则保存不执行服务启停。").font(.callout).foregroundStyle(.secondary)
                HStack {
                    Button("重新读取告警") { Task { await reload() } }.disabled(loading)
                    Spacer()
                    Button("新建规则") { openEditor(nil) }.disabled(loading || store.capabilities?.allowsAlertOperation(.alertRuleSave) != true || store.serviceCatalog == nil)
                }
                if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
                if let receivedAt { Text("最近读取 " + receivedAt.formatted(date: .numeric, time: .standard)).font(.caption).foregroundStyle(.secondary) }
                GroupBox("规则与当前判定") {
                    LazyVStack(alignment: .leading, spacing: 15) {
                        if receivedAt != nil && rules.isEmpty { Text("尚未配置规则；没有启用规则时不会新增告警采样。").foregroundStyle(.secondary) }
                        ForEach(rules) { rule in
                            HStack(alignment: .top) {
                                VStack(alignment: .leading, spacing: 5) {
                                    Text(rule.name).font(.headline)
                                    Text((rule.metric?.title ?? "当前应用不支持的指标") + " · 修订\(rule.revision) · " + (rule.isEnabled ? "启用" : "停用")).font(.caption)
                                    Text("目标：" + alertValue(rule.document["target"]) + " · 目录修订\(rule.catalogRevision)").font(.caption).foregroundStyle(.secondary)
                                    if let state = states.first(where: { $0.ruleId == rule.id }) {
                                        Text(alertStatus(state.status) + " · " + alertReason(state.reason)).font(.callout)
                                        if let value = state.value { Text("最近值 " + value.formatted(.number.precision(.fractionLength(0...2))) + " " + (rule.metric?.unit ?? "")).font(.caption) }
                                    } else { Text("尚无判定记录").font(.caption).foregroundStyle(.secondary) }
                                }
                                Spacer()
                                Button("编辑规则") { openEditor(rule) }.disabled(store.capabilities?.allowsAlertOperation(.alertRuleSave) != true || store.serviceCatalog == nil)
                            }
                            Divider()
                        }
                    }.padding(8)
                }
                HStack {
                    Text("告警记录").font(.title3.bold())
                    Picker("范围", selection: $activeOnly) { Text("尚未关闭").tag(true); Text("全部历史").tag(false) }.pickerStyle(.segmented).frame(width: 240).disabled(loading)
                    Spacer(); Text("每页最多100条").font(.caption).foregroundStyle(.secondary)
                }
                if receivedAt != nil && incidents.isEmpty { Text("本次查询范围内没有记录。").foregroundStyle(.secondary) }
                LazyVStack(alignment: .leading, spacing: 12) {
                    ForEach(incidents) { incident in
                        Button {
                            do { detail = AlertDetailContext(incident: incident, controller: try store.management().node, generation: store.controlGeneration, identity: store.capabilities?.identity ?? "") }
                            catch { self.error = error.localizedDescription }
                        } label: {
                            HStack {
                                VStack(alignment: .leading, spacing: 5) {
                                    Text(incident.rule.name).font(.headline)
                                    Text(incident.resolvedAt == nil ? "尚未关闭" : alertStatus(incident.closeReason ?? "unknown"))
                                    Text("触发 " + alertDate(incident.openedAt) + " · 规则修订\(incident.rule.revision)").font(.caption).foregroundStyle(.secondary)
                                }
                                Spacer(); Text(incident.acknowledgedBy == nil ? "未确认" : "已确认"); Image(systemName: "chevron.right")
                            }.padding(12).frame(maxWidth: .infinity, alignment: .leading)
                        }.buttonStyle(.plain).background(.background, in: RoundedRectangle(cornerRadius: 10))
                    }
                }
                HStack {
                    Button("上一页") { cursors.removeLast(); clearPage(); Task { await reload() } }.disabled(loading || cursors.count == 1)
                    Text("第\(cursors.count)页").font(.caption)
                    Button("更早一页") { if let nextBefore { cursors.append(nextBefore); clearPage(); Task { await reload() } } }.disabled(loading || nextBefore == nil)
                    Spacer()
                }
                Text("本机通知不替代设备、服务和业务入口的实际健康核对。").font(.caption).foregroundStyle(.secondary)
            }
        }
        .task {
            while !Task.isCancelled {
                await reload()
                do { try await Task.sleep(nanoseconds: 10_000_000_000) } catch { return }
            }
        }
        .onChange(of: activeOnly) { _, _ in cursors = [nil]; clearPage(); Task { await reload() } }
        .sheet(item: $editor, onDismiss: { Task { await reload() } }) { AlertRuleEditor(context: $0).environmentObject(store) }
        .sheet(item: $detail, onDismiss: { Task { await reload() } }) { AlertIncidentDetails(context: $0).environmentObject(store) }
    }
    private func clearPage() { incidents = []; nextBefore = nil; receivedAt = nil }
    private func openEditor(_ rule: AlertRule?) {
        do {
            guard let catalog = store.serviceCatalog, let identity = store.capabilities?.identity else { throw ValidationError("请先读取目录和认证身份") }
            editor = AlertEditorContext(rule: rule, catalog: catalog, controller: try store.management().node, generation: store.controlGeneration, identity: identity)
        } catch { self.error = error.localizedDescription }
    }
    private func reload() async {
        guard !loading, store.capabilities?.alerts == true else { return }
        loading = true; defer { loading = false }
        let generation = store.controlGeneration, before = currentBefore, active = activeOnly
        do {
            let client = try store.management()
            let rules: [AlertRule] = try await client.call("alerts.rules")
            let states: [AlertState] = try await client.call("alerts.states")
            var params: [String: RPCValue] = ["limit":.int(100),"active_only":.bool(active)]
            if let before { params["before"] = .int(before) }
            let page: AlertIncidentPage = try await client.call("alerts.list", params)
            try page.validate(limit: 100, before: before, activeOnly: active)
            guard generation == store.controlGeneration, before == currentBefore, active == activeOnly, !Task.isCancelled else { return }
            guard rules.count <= 256, Set(rules.map(\.id)).count == rules.count, states.count <= 256, Set(states.map(\.id)).count == states.count else { throw ValidationError("规则或状态目录身份重复或超限") }
            self.rules = rules; self.states = states; incidents = page.items; nextBefore = page.nextBefore; receivedAt = Date(); error = nil
        } catch { if !Task.isCancelled && generation == store.controlGeneration { self.error = "告警读取未完成；保留上次快照：" + error.localizedDescription } }
    }
}

private struct AlertRuleEditor: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let context: AlertEditorContext
    @AlertViewState private var draft: AlertRuleDraft?
    @AlertViewState private var threshold = "90"
    @AlertViewState private var clear = "80"
    @AlertViewState private var duration = "60"
    @AlertViewState private var recovery = "30"
    @AlertViewState private var prepared: AlertPreparedAction?
    @AlertViewState private var error: String?
    @AlertViewState private var saving = false
    private var signature: [String] { [draft?.name ?? "", draft?.metric.rawValue ?? "", draft?.target ?? "", draft?.isEnabled == true ? "1":"0", threshold,clear,duration,recovery] }
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack { Text(context.rule == nil ? "新建告警规则":"编辑告警规则").font(.title2.bold()); Spacer(); Button("关闭") { dismiss() }.disabled(saving) }
            ScrollView {
                if let draft {
                    Form {
                        TextField("规则名称", text: binding(\.name))
                        Picker("指标", selection: binding(\.metric)) { ForEach(AlertMetric.allCases) { Text($0.title).tag($0) } }
                        Picker("目标", selection: binding(\.target)) {
                            Text("请选择目标").tag("")
                            ForEach(targets(for: draft.metric), id: \.0) { Text($0.1).tag($0.0) }
                        }
                        if !draft.metric.isBoolean {
                            TextField("触发阈值（" + draft.metric.unit + "）", text: $threshold)
                            TextField("恢复阈值（" + draft.metric.unit + "）", text: $clear)
                        } else { Text("状态指标：异常1触发，正常0恢复。").font(.caption) }
                        TextField("连续异常秒数（0至86400）", text: $duration)
                        TextField("连续恢复秒数（0至86400）", text: $recovery)
                        Toggle("启用此规则", isOn: binding(\.isEnabled))
                        Text("保存绑定目录修订\(context.catalog.registryRevision ?? 0)；保存不会启动或停止服务。服务未就绪规则表示要求服务运行，有意停服务前请调整或静默规则。").font(.caption).foregroundStyle(.secondary)
                        if let old = context.rule, old.catalogRevision != context.catalog.registryRevision { Text("原规则绑定目录\(old.catalogRevision)，本次保存会重新绑定当前目录。").foregroundStyle(.orange) }
                    }.formStyle(.grouped)
                }
                if let prepared, case let .object(document)? = prepared.payload["document"] {
                    GroupBox("本次配置变更") {
                        VStack(alignment: .leading, spacing: 7) {
                            ForEach(document.keys.sorted(), id: \.self) { key in
                                if context.rule?.document[key] != document[key] {
                                    Text(fieldName(key) + "：" + alertValue(context.rule?.document[key]) + " → " + alertValue(document[key])).font(.callout)
                                }
                            }
                            Text("启用后协调节点按规则采样；停用或修改会关闭原规则的当前告警，关闭原因记为停用或规则调整，不代表健康恢复。").font(.caption).foregroundStyle(.secondary)
                        }.frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
            }
            SubmissionRecoveryView().environmentObject(store)
            if let error { Text(error).foregroundStyle(.orange) }
            HStack {
                Button("检查配置") { prepare() }.disabled(draft == nil || saving)
                Spacer()
                Button("保存已检查配置") { Task { await save() } }.disabled(prepared == nil || saving || store.capabilities?.allowsAlertOperation(.alertRuleSave) != true || store.pendingSubmission != nil || store.submissionInFlight || store.submissionStorageError != nil)
            }
        }.padding(24).frame(width: 660, height: 690)
        .task {
            do {
                let value = try context.rule.map { try AlertRuleDraft(rule: $0, catalog: context.catalog) } ?? AlertRuleDraft(catalog: context.catalog)
                draft = value; threshold = String(value.threshold); clear = String(value.clearThreshold); duration = String(value.forSeconds); recovery = String(value.recoverSeconds)
            } catch { self.error = error.localizedDescription }
        }
        .onChange(of: signature) { _, _ in prepared = nil }
        .onChange(of: draft?.metric) { _, metric in
            if let metric, !targets(for: metric).contains(where: { $0.0 == draft?.target }) { draft?.target = "" }
        }
    }
    private func binding<Value>(_ path: WritableKeyPath<AlertRuleDraft, Value>) -> Binding<Value> {
        Binding(get: { draft![keyPath: path] }, set: { draft?[keyPath: path] = $0 })
    }
    private func targets(for metric: AlertMetric) -> [(String,String)] {
        if metric.targetsService { return context.catalog.services.keys.sorted().map { ($0, context.catalog.services[$0]!.label) } }
        return context.catalog.nodes.keys.sorted().filter { !metric.requiresSpark || context.catalog.nodes[$0]?.role == "spark" }.map { ($0, context.catalog.nodes[$0]!.label) }
    }
    private func fieldName(_ key: String) -> String { ["name":"名称","metric":"指标","target":"目标","threshold":"触发阈值","clear_threshold":"恢复阈值","for_seconds":"连续异常秒数","recover_seconds":"连续恢复秒数","enabled":"规则状态"][key] ?? key }
    private func prepare() {
        do {
            guard var value = draft, let forSeconds = Int(duration), let recoverSeconds = Int(recovery) else { throw ValidationError("请输入整数持续秒数") }
            value.threshold = value.metric.isBoolean ? 1 : try AlertRuleDraft.parseThreshold(threshold)
            value.clearThreshold = value.metric.isBoolean ? 0 : try AlertRuleDraft.parseThreshold(clear)
            value.forSeconds = forSeconds; value.recoverSeconds = recoverSeconds
            let payload = try value.checkedParameters(catalog: context.catalog, replacing: context.rule)
            prepared = AlertPreparedAction(action: .alertRuleSave, payload: payload); error = nil
        } catch { prepared = nil; self.error = error.localizedDescription }
    }
    private func save() async {
        guard let prepared else { return }; saving = true; defer { saving = false }
        if await store.submitAlertOperation(prepared.action, payload: prepared.payload, controller: context.controller, identity: context.identity, generation: context.generation, reviewedAt: prepared.reviewedAt) { dismiss() }
    }
}

private struct AlertIncidentDetails: View {
    @EnvironmentObject var store: AppStore
    let context: AlertDetailContext
    @AlertViewState private var current: AlertIncident?
    @AlertViewState private var events: [AlertEvent] = []
    @AlertViewState private var afterStack = [0]
    @AlertViewState private var nextAfter = 0
    @AlertViewState private var seconds = "3600"
    @AlertViewState private var prepared: AlertPreparedAction?
    @AlertViewState private var error: String?
    @AlertViewState private var loading = false
    @AlertViewState private var saving = false
    @Environment(\.dismiss) private var dismiss
    var body: some View {
        VStack(alignment: .leading, spacing: 15) {
            HStack { Text("告警详情").font(.title2.bold()); Spacer(); Button("关闭") { dismiss() }.disabled(saving) }
            ScrollView {
                if let current {
                    VStack(alignment: .leading, spacing: 8) {
                        Text(current.rule.name).font(.headline)
                        Text(current.id).font(.caption.monospaced()).textSelection(.enabled)
                        Text("事件版本\(current.version) · 原规则修订\(current.rule.revision)")
                        Text("触发 " + alertDate(current.openedAt) + " · " + (current.resolvedAt == nil ? "尚未关闭" : alertStatus(current.closeReason ?? "unknown") + " " + alertDate(current.resolvedAt)))
                        Text("确认人：" + (current.acknowledgedBy ?? "未确认") + " · 静默截止：" + alertDate(current.silencedUntil))
                        Text("确认仅表示知悉；静默保留故障与恢复记录，不执行自动修复。时间来自服务器，事件按序号排列，时钟回退可能使时间不连续。").font(.caption).foregroundStyle(.secondary)
                        HStack {
                            Button("检查确认操作") { prepare(.alertAcknowledge) }.disabled(!can(.alertAcknowledge))
                            TextField("静默秒数", text: $seconds).frame(width: 100)
                            Button("检查静默") { prepare(.alertSilence) }.disabled(!can(.alertSilence))
                            Button("检查解除静默") { prepare(.alertSilence, unsilence: true) }.disabled(!can(.alertSilence) || current.silencedUntil == nil)
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading)
                }
                if let prepared {
                    GroupBox("确认本次操作") {
                        VStack(alignment: .leading, spacing: 8) {
                            Text(prepared.action.displayName + " · 原事件版本 " + alertValue(prepared.payload["expected_version"]))
                            if prepared.action == .alertSilence { Text("静默秒数 " + alertValue(prepared.payload["seconds"]) + "；0表示解除静默。") }
                            Button("提交已检查操作") { Task { await submit(prepared) } }.disabled(saving || store.capabilities?.allowsAlertOperation(prepared.action) != true || context.generation != store.controlGeneration || store.pendingSubmission != nil || store.submissionInFlight || store.submissionStorageError != nil)
                        }.frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
                Divider(); Text("原告警事件记录").font(.headline)
                ForEach(events) { event in
                    VStack(alignment: .leading, spacing: 4) {
                        Text("#\(event.seq) " + alertStatus(event.kind) + " · " + alertDate(event.at))
                        if let actor = event.actor { Text("操作人 " + actor).font(.caption) }
                        if case let .string(reason)? = event.payload["reason"] { Text(alertReason(reason)).font(.caption).foregroundStyle(.secondary) }
                        if let value = event.payload["value"] { Text("观察值 " + alertValue(value)).font(.caption) }
                    }.frame(maxWidth: .infinity, alignment: .leading).padding(.vertical, 5)
                }
                HStack {
                    Button("前一页事件") { afterStack.removeLast(); Task { await reload() } }.disabled(loading || afterStack.count == 1)
                    Button("后一页事件") { afterStack.append(nextAfter); Task { await reload() } }.disabled(loading || events.count < 100 || nextAfter <= (afterStack.last ?? 0))
                }
            }
            SubmissionRecoveryView().environmentObject(store)
            if let error { Text(error).foregroundStyle(.orange) }
            Button("重新读取原告警") { Task { await reload() } }.disabled(loading || saving)
        }.padding(24).frame(width: 760, height: 640)
        .task { current = context.incident; await reload() }
        .onChange(of: seconds) { _, _ in prepared = nil }
    }
    private func can(_ action: ManagedOperation) -> Bool { current?.resolvedAt == nil && store.capabilities?.allowsAlertOperation(action) == true && !loading && !saving }
    private func prepare(_ action: ManagedOperation, unsilence: Bool = false) {
        do {
            guard let current, let duration = Int(action == .alertAcknowledge || unsilence ? "0":seconds) else { throw ValidationError("静默秒数须为0至86400的整数") }
            prepared = AlertPreparedAction(action: action, payload: try current.parameters(action: action, seconds: duration)); error = nil
        } catch { prepared = nil; self.error = error.localizedDescription }
    }
    private func submit(_ action: AlertPreparedAction) async {
        saving = true; defer { saving = false }
        if await store.submitAlertOperation(action.action, payload: action.payload, controller: context.controller, identity: context.identity, generation: context.generation, reviewedAt: action.reviewedAt) { prepared = nil; await reload() }
    }
    private func reload() async {
        guard !loading, context.generation == store.controlGeneration else { return }; loading = true; defer { loading = false }
        do {
            let client = ManagementClient(node: context.controller), after = afterStack.last ?? 0
            let incident: AlertIncident = try await client.call("alerts.get", ["incident_id":.string(context.incident.id)])
            let page: AlertEventPage = try await client.call("alerts.events", ["incident_id":.string(context.incident.id),"after":.int(after),"limit":.int(100)])
            try page.validate(after: after, incidentId: context.incident.id)
            guard incident.id == context.incident.id, context.generation == store.controlGeneration, !Task.isCancelled else { return }
            current = incident; events = page.items; nextAfter = page.nextAfter; prepared = nil; error = nil
        } catch { if !Task.isCancelled { self.error = "原告警读取未完成：" + error.localizedDescription } }
    }
}

struct AlertOperationResultView: View {
    let outcome: AlertOperationOutcome
    var body: some View {
        GroupBox("告警管理结果") {
            VStack(alignment: .leading, spacing: 8) {
                Text(outcome.operation.displayName + "完成").font(.headline)
                if let rule = outcome.rule { Text(rule.name + " · 修订\(rule.revision) · " + (rule.isEnabled ? "启用":"停用")) }
                if let incident = outcome.incident { Text(incident.rule.name + " · 事件版本\(incident.version)"); Text(incident.id).font(.caption.monospaced()) }
                Text("此任务更新了告警管理状态，没有执行设备动作。").font(.caption).foregroundStyle(.secondary)
            }.frame(maxWidth: .infinity, alignment: .leading).padding(8)
        }
    }
}
