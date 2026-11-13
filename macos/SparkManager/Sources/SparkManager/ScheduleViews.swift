import SwiftUI
import SparkCore

private typealias ScheduleState<Value> = SwiftUI.State<Value>
private func scheduleNumber(_ value: RPCValue?) -> Double? {
    switch value { case let .number(n): return n; case let .int(n): return Double(n); default: return nil }
}
private func scheduleText(_ value: RPCValue?) -> String {
    if case let .string(text) = value { return text }; return "未知"
}
private func scheduleDate(_ value: RPCValue?, timezone: String = "Asia/Shanghai") -> String {
    guard let n = scheduleNumber(value) else { return "无下一次时间" }
    let format = DateFormatter(); format.timeZone = TimeZone(identifier: timezone); format.dateFormat = "yyyy-MM-dd HH:mm:ss"
    return format.string(from: Date(timeIntervalSince1970: n)) + " · " + timezone
}

struct ScheduleConsoleView: View {
    @EnvironmentObject var store: AppStore
    @ScheduleState private var items: [ScheduledItem] = []
    @ScheduleState private var next: Int?
    @ScheduleState private var includeArchived = false
    @ScheduleState private var loading = false
    @ScheduleState private var loaded = false
    @ScheduleState private var error: String?
    @ScheduleState private var editing: ScheduledItem?
    @ScheduleState private var history: ScheduledItem?
    @ScheduleState private var creating = false
    @ScheduleState private var caps: ControllerCapabilities?
    @ScheduleState private var controller: NodeConnection?
    var body: some View {
        GroupBox("预约任务") {
            VStack(alignment: .leading, spacing: 12) {
                HStack {
                    Toggle("包含已归档", isOn: $includeArchived).toggleStyle(.checkbox).disabled(loading)
                    Spacer(); Button("重新读取") { Task { await load() } }.disabled(loading)
                    Button("新建预约") { creating = true }.disabled(caps?.scheduleTaskActions?.contains("schedule_save") != true || caps?.role != "admin" || loading)
                }
                Text("协调节点独立计时；关闭Mac不会取消预约。错过允许启动窗口不补跑。时间按预约时区显示。").font(.caption).foregroundStyle(.secondary)
                if caps?.schedules != true { Text("当前组件尚未提供预约能力，不能据此判断没有预约。").foregroundStyle(.secondary) }
                else if loaded && items.isEmpty { Text("本次查询没有预约。") }
                if let monitor = caps?.scheduleMonitor {
                    Text("调度状态：" + scheduleText(monitor["status"]) + " · " + scheduleDate(monitor["at"])).font(.caption).foregroundStyle(.secondary)
                }
                ForEach(items) { item in
                    VStack(alignment: .leading, spacing: 6) {
                        HStack { Text(scheduleText(item.definition.document["name"])).font(.headline); Text("修订\(item.definition.revision)" + (item.archived ? " · 已归档" : "")).font(.caption); Spacer() }
                        Text("下一次：" + scheduleDate(item.runtime["next_at"], timezone: scheduleText(item.definition.document["timezone"]))).font(.caption)
                        Text("调度记录：" + scheduleText(item.runtime["last_status"])).font(.caption).foregroundStyle(.secondary)
                        HStack {
                            Button("编辑") { editing = item }.disabled(item.archived || (try? item.definition.saveParameters()) == nil || caps?.scheduleTaskActions?.contains("schedule_save") != true || caps?.role != "admin")
                            Button("发生历史") { history = item }
                            Button("归档", role: .destructive) {
                                guard let controller, let identity = caps?.identity else { return }
                                let generation = store.controlGeneration
                                Task {
                                    _ = await store.submitScheduleConfiguration(.scheduleArchive, payload: ["schedule_id": .string(item.id), "expected_revision": .int(item.definition.revision)], controller: controller, identity: identity, generation: generation)
                                    await load()
                                }
                            }.disabled(item.archived || store.submissionInFlight || caps?.scheduleTaskActions?.contains("schedule_archive") != true || caps?.role != "admin")
                        }
                    }.padding(10).frame(maxWidth: .infinity, alignment: .leading).background(.background, in: RoundedRectangle(cornerRadius: 10))
                }
                if next != nil { Button("读取更早预约") { Task { await load(more: true) } }.disabled(loading) }
                if loading { ProgressView("正在读取预约…") }
                if let error { Text("读取未完成，已有内容可能过期：" + error).foregroundStyle(.orange) }
            }.padding(8)
        }
        .task { await load() }
        .onChange(of: includeArchived) { _, _ in Task { await load() } }
        .sheet(isPresented: $creating, onDismiss: { Task { await load() } }) {
            if let caps, let controller { ScheduleEditor(original: nil, caps: caps, controller: controller).environmentObject(store) }
        }
        .sheet(item: $editing, onDismiss: { Task { await load() } }) { item in
            if let caps, let controller { ScheduleEditor(original: item.definition, caps: caps, controller: controller).environmentObject(store) }
        }
        .sheet(item: $history) { item in ScheduleHistoryView(schedule: item.definition).environmentObject(store) }
    }
    private func load(more: Bool = false) async {
        guard !loading else { return }; loading = true; defer { loading = false }
        let generation = store.controlGeneration, archived = includeArchived, before = more ? next : nil
        do {
            let client = try store.management()
            let current: ControllerCapabilities = try await client.call("system.capabilities")
            guard generation == store.controlGeneration else { return }
            caps = current; controller = client.node
            guard current.schedules == true else { items = []; next = nil; loaded = false; error = nil; return }
            var p: [String: RPCValue] = ["limit": .int(50), "include_archived": .bool(archived)]
            if let before { p["before"] = .int(before) }
            let page: ScheduledPage = try await client.call("schedules.list", p)
            try page.validate(limit: 50, before: before, includeArchived: archived)
            guard generation == store.controlGeneration, archived == includeArchived else { return }
            if more { guard Set(items.map(\.id)).isDisjoint(with: page.items.map(\.id)) else { throw ValidationError("预约跨页重复，请重新读取") } }
            items = more ? items + page.items : page.items; next = page.nextBefore; loaded = true; error = nil
        } catch { guard generation == store.controlGeneration else { return }; self.error = error.localizedDescription }
    }
}

private struct ScheduleEditor: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let original: ScheduledDefinition?
    let caps: ControllerCapabilities
    let controller: NodeConnection
    @ScheduleState private var name = ""
    @ScheduleState private var description = ""
    @ScheduleState private var action = "inspect"
    @ScheduleState private var selectedMode = ""
    @ScheduleState private var first = Date().addingTimeInterval(300)
    @ScheduleState private var recurring = false
    @ScheduleState private var interval = "86400"
    @ScheduleState private var grace = "60"
    @ScheduleState private var timezone = "Asia/Shanghai"
    @ScheduleState private var enabled = true
    @ScheduleState private var rebind = false
    @ScheduleState private var generation: UUID?
    @ScheduleState private var saving = false
    @ScheduleState private var error: String?
    private var originalTarget: [String: RPCValue] { if case let .object(p)? = original?.document["payload"] { return p }; return [:] }
    private func token(_ p: [String: RPCValue]) -> String { scheduleText(p["mode_id"]) + ":" + (scheduleNumber(p["revision"]).map { String(Int($0)) } ?? "") }
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text(original == nil ? "新建预约" : "保存预约新修订").font(.title2.bold())
            Form {
                TextField("名称", text: $name); TextField("说明", text: $description)
                Picker("操作", selection: $action) {
                    Text("只读巡检").tag("inspect")
                    if caps.scheduledActions?.contains("create_backup") == true || original?.document["action"] == .string("create_backup") { Text("管理配置备份").tag("create_backup") }
                    if caps.scheduledActions?.contains("apply_mode") == true || original?.document["action"] == .string("apply_mode") { Text("应用模式修订").tag("apply_mode") }
                }
                if action == "apply_mode" {
                    Picker("固定模式修订", selection: $selectedMode) {
                        Text("请选择模式").tag("")
                        if !originalTarget.isEmpty { Text("保留原绑定 · " + token(originalTarget)).tag(token(originalTarget)) }
                        ForEach(store.modes.filter { $0.id + ":" + String($0.revision) != token(originalTarget) }) { mode in Text(mode.name + " · 修订\(mode.revision)").tag(mode.id + ":" + String(mode.revision)) }
                    }
                    Toggle("重新绑定当前控制权版本", isOn: $rebind)
                }
                Picker("时区", selection: $timezone) { Text("北京时间").tag("Asia/Shanghai"); Text("UTC").tag("UTC") }
                DatePicker("首次执行", selection: $first).environment(\.timeZone, TimeZone(identifier: timezone) ?? .gmt)
                Toggle("按固定间隔循环", isOn: $recurring)
                if recurring { TextField("间隔秒数（60至2592000）", text: $interval) }
                TextField("允许启动窗口秒数（1至300）", text: $grace)
                Toggle("启用预约", isOn: $enabled)
            }
            Text("保存不立即执行。模式绑定确切修订；执行时再检查权限、资源、依赖和排空。归档或修改预约不取消已受理任务。").font(.caption).foregroundStyle(.secondary)
            if let error { Text(error).foregroundStyle(.orange) }
            HStack { Spacer(); Button("取消") { dismiss() }.disabled(saving); Button(saving ? "保存中…" : "保存预约") { Task { await save() } }.disabled(saving || generation == nil || store.submissionInFlight || store.pendingSubmission != nil || store.submissionStorageError != nil).keyboardShortcut(.defaultAction) }
        }.padding(24).frame(width: 620)
        .onAppear {
            generation = store.controlGeneration
            if let original {
                do {
                    _ = try original.saveParameters(); let d = original.document
                    name = scheduleText(d["name"]); description = scheduleText(d["description"]); action = scheduleText(d["action"])
                    selectedMode = token(originalTarget); timezone = scheduleText(d["timezone"])
                    first = Date(timeIntervalSince1970: scheduleNumber(d["first_run_at"])!); grace = String(Int(scheduleNumber(d["grace_seconds"])!)); enabled = d["enabled"] == .bool(true)
                    recurring = d["interval_seconds"] != .null
                    if recurring { interval = String(Int(scheduleNumber(d["interval_seconds"])!)) }
                } catch { self.error = error.localizedDescription; generation = nil }
            }
        }
    }
    private func save() async {
        saving = true; defer { saving = false }
        do {
            guard let generation, generation == store.controlGeneration, let window = Int(grace), !recurring || Int(interval) != nil else { throw ValidationError("连接或时间设置无效，请重新核对") }
            var target: [String: RPCValue] = [:]
            if action == "apply_mode" {
                if selectedMode == token(originalTarget), !originalTarget.isEmpty { target = originalTarget }
                else {
                    guard let mode = store.modes.first(where: { $0.id + ":" + String($0.revision) == selectedMode }), let control = caps.controlGeneration else { throw ValidationError("请选择支持的模式修订与控制版本") }
                    target = ["mode_id": .string(mode.id), "revision": .int(mode.revision), "control_generation": .string(control)]
                }
                if rebind { guard let control = caps.controlGeneration else { throw ValidationError("当前控制权版本未知") }; target["control_generation"] = .string(control) }
            }
            let d: [String: RPCValue] = ["name": .string(name), "description": .string(description), "action": .string(action), "payload": .object(target), "first_run_at": .number(first.timeIntervalSince1970), "interval_seconds": recurring ? .int(Int(interval)!) : .null, "timezone": .string(timezone), "enabled": .bool(enabled), "grace_seconds": .int(window)]
            try ScheduledDefinition.validateDocument(d)
            var p: [String: RPCValue] = ["document": .object(d)]
            if let original { p["schedule_id"] = .string(original.id); p["expected_revision"] = .int(original.revision) }
            guard await store.submitScheduleConfiguration(.scheduleSave, payload: p, controller: controller, identity: caps.identity, generation: generation) else { throw ValidationError(store.submissionNotice ?? "预约保存待确认") }
            dismiss()
        } catch { self.error = error.localizedDescription }
    }
}

private struct ScheduleHistoryView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let schedule: ScheduledDefinition
    @ScheduleState private var items: [ScheduledRun] = []
    @ScheduleState private var next: Int?
    @ScheduleState private var loading = false
    @ScheduleState private var error: String?
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack { Text("预约发生历史").font(.title2.bold()); Spacer(); Button("关闭") { dismiss() } }
            Text("已触发入队不代表任务完成；修改预约后，历史任务仍按原修订核对。").font(.caption).foregroundStyle(.secondary)
            ScrollView { VStack(alignment: .leading, spacing: 12) { ForEach(items) { run in
                VStack(alignment: .leading, spacing: 4) {
                    Text(scheduleDate(.number(run.scheduledAt), timezone: scheduleText(schedule.document["timezone"])) + " · 修订\(run.revision)")
                    if run.status == "submitted" { Text("已触发入队 · 任务：" + taskStatus(run.taskStatus ?? "unknown")) }
                    else if run.isKnownNotSubmitted { Text("未执行 · " + run.status + " · " + (run.reason ?? "原因未知")) }
                    else { Text("发生状态：" + run.status + (run.taskStatus.map { " · 任务：" + taskStatus($0) } ?? "")) }
                    if let id = run.taskId { Text("原任务：" + id).font(.caption.monospaced()).textSelection(.enabled) }
                    if run.skippedSlots > 0 { Text("本次记录合计跳过\(run.skippedSlots)个时间槽，未补跑").font(.caption) }
                }
            } } }
            if let error { Text(error).foregroundStyle(.orange) }
            if loading { ProgressView() }
            HStack { Button("重新读取") { Task { await load() } }; if next != nil { Button("更早记录") { Task { await load(more: true) } } } }.disabled(loading)
        }.padding(24).frame(width: 680, height: 520).task { await load() }
    }
    private func load(more: Bool = false) async {
        guard !loading else { return }; loading = true; defer { loading = false }
        let generation = store.controlGeneration, before = more ? next : nil
        do {
            var p: [String: RPCValue] = ["schedule_id": .string(schedule.id), "limit": .int(50)]
            if let before { p["before"] = .int(before) }
            let page: ScheduledRunPage = try await store.management().call("schedules.runs", p)
            try page.validate(limit: 50, before: before, scheduleId: schedule.id)
            guard generation == store.controlGeneration else { return }
            items = more ? items + page.items : page.items; next = page.nextBefore; error = nil
        } catch { guard generation == store.controlGeneration else { return }; self.error = error.localizedDescription }
    }
}
