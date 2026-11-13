import SwiftUI
import AppKit
import UserNotifications
import SparkCore

@MainActor
final class AlertNotificationController: ObservableObject {
    @Published private(set) var ledger: AlertNotificationLedger?
    @Published private(set) var status = "本机告警通知默认关闭"
    @Published private(set) var permission = "系统权限尚未查询"
    @Published private(set) var error: String?
    @Published private(set) var busy = false
    @Published private(set) var disabling = false
    private weak var store: AppStore?
    private let persistence: AlertNotificationStore?
    private var monitor: Task<Void, Never>?
    private var optOut: Task<Void, Never>?
    private let work = AlertNotificationWork()
    private var closing = true
    private struct Context {
        let node: NodeConnection
        let generation: UUID
        let identity: String
        let scope: AlertNotificationScope
        let workToken: UUID
    }
    init(store: AppStore, directory: URL) {
        self.store = store
        do { persistence = try AlertNotificationStore(directory: directory) }
        catch { persistence = nil; self.error = "通知状态存储未能打开：" + error.localizedDescription }
    }
    var supported: Bool { store?.capabilities?.alerts == true }
    var enabledForCurrentConnection: Bool {
        guard let context = try? context() else { return false }
        return ledger?.scope == context.scope && ledger?.enabled == true
    }
    func start() {
        guard monitor == nil else { return }
        closing = false; work.start()
        monitor = Task { [weak self] in
            while !Task.isCancelled, self != nil {
                await self?.refresh()
                do { try await Task.sleep(nanoseconds: 10_000_000_000) } catch { return }
            }
        }
    }
    @discardableResult
    func stop() -> [Task<Void, Never>] {
        closing = true
        let tasks = [monitor, work.stop(), optOut].compactMap { $0 }
        monitor = nil
        for task in tasks { task.cancel() }
        return tasks
    }
    func invalidate() { ledger = nil; status = "原连接已变化，等待读取当前通知范围"; error = nil }
    private func context() throws -> Context {
        guard let store, let caps = store.capabilities, caps.alerts == true else { throw ValidationError("当前协调组件或身份尚未提供告警协议，本机通知暂停") }
        let node = try store.management().node
        return Context(node: node, generation: store.controlGeneration, identity: caps.identity,
                       scope: try AlertNotificationScope(controller: node, identity: caps.identity), workToken: try work.token())
    }
    private func check(_ context: Context) throws {
        try work.check(context.workToken)
        guard let store, context.generation == store.controlGeneration, try store.management().node == context.node,
              store.capabilities?.identity == context.identity, store.capabilities?.alerts == true else { throw ValidationError("原通知连接、认证身份或能力已变化") }
    }
    private func read(_ scope: AlertNotificationScope) async throws -> AlertNotificationLedger? {
        guard let persistence else { throw ValidationError("通知状态存储不可用") }
        return try await Task.detached(priority: .utility) { try persistence.load(scope: scope) }.value
    }
    private func save(_ next: AlertNotificationLedger, replacing previous: AlertNotificationLedger?) async throws {
        guard let persistence else { throw ValidationError("通知状态存储不可用") }
        try await Task.detached(priority: .utility) { try persistence.save(next, replacing: previous) }.value
    }
    private func freshCapabilities(_ context: Context) async throws -> ControllerCapabilities {
        let caps: ControllerCapabilities = try await ManagementClient(node: context.node).call("system.capabilities")
        try check(context)
        guard caps.identity == context.identity, caps.alerts == true else { throw ValidationError("通知采集的原身份或告警能力已变化") }
        return caps
    }
    private func systemAllowsNotifications() async -> Bool {
        let settings = await UNUserNotificationCenter.current().notificationSettings()
        switch settings.authorizationStatus {
        case .authorized: permission = "系统已授权"
        case .denied: permission = "系统已拒绝，请在系统设置 → 通知中调整"
        case .notDetermined: permission = "尚未授权，需要主动点击启用"
        case .provisional: permission = "系统临时授权"
        default: permission = "系统权限未知"
        }
        return [.authorized, .provisional].contains(settings.authorizationStatus) &&
            (settings.notificationCenterSetting == .enabled || settings.alertSetting == .enabled)
    }
    func setEnabled(_ enabled: Bool) async {
        if !enabled { await disableLoadedScope(); return }
        await run { [weak self] in
            guard let self else { return }
            if await self.enableCurrentConnection() { await self.refreshCurrentConnection() }
        }
    }
    private func run(_ action: @escaping @MainActor () async -> Void) async {
        guard !busy, !disabling, !closing else { return }
        busy = true; defer { busy = false }
        _ = await work.perform(action)
    }
    private func enableCurrentConnection() async -> Bool {
        do {
            let context = try context()
            _ = try await freshCapabilities(context)
            let settings = await UNUserNotificationCenter.current().notificationSettings()
            try check(context)
            if settings.authorizationStatus == .notDetermined {
                // 仅由“授权并启用”按钮路径请求，不在启动、轮询或预览时弹授权。
                _ = try await UNUserNotificationCenter.current().requestAuthorization(options: [.alert])
                try check(context)
            }
            guard await systemAllowsNotifications() else { throw ValidationError("系统尚未允许本机通知，未启用此连接") }
            try check(context)
            let previous = try await read(context.scope)
            try check(context)
            var next = previous ?? AlertNotificationLedger(scope: context.scope)
            next.setEnabled(true)
            try await save(next, replacing: previous)
            try check(context)
            ledger = next; error = nil
            status = "已启用，正在建立观察起点"
            return true
        } catch { self.error = error.localizedDescription; return false }
    }
    private func disableLoadedScope() async {
        guard !disabling, !closing, let scope = ledger?.scope else { return }
        // 先使所有旧工作代际失效；本机关闭不等待远端在线或网络请求收尾。
        _ = work.stop()
        disabling = true
        let task = Task { @MainActor [weak self] in
            guard let self else { return }
            for attempt in 0..<3 {
                do {
                    guard let current = try await self.read(scope) else { throw ValidationError("原通知状态文件缺失，请核对存储") }
                    var disabled = current; disabled.setEnabled(false)
                    try await self.save(disabled, replacing: current)
                    if self.ledger?.scope == scope {
                        self.ledger = disabled; self.error = nil; self.status = "已载入范围的本机通知已关闭"
                    }
                    return
                } catch { if attempt == 2 { self.error = "本机关闭未确认：" + error.localizedDescription } }
            }
        }
        optOut = task
        await task.value
        optOut = nil; disabling = false
        if !closing { work.start() }
    }
    func refresh() async {
        await run { [weak self] in await self?.refreshCurrentConnection() }
    }
    private func refreshCurrentConnection() async {
        guard !Task.isCancelled else { return }
        guard supported else { status = "未取得可用告警协议，本机通知暂停"; error = nil; return }
        do {
            let context = try context()
            let previous = try await read(context.scope)
            try check(context)
            let current = previous ?? AlertNotificationLedger(scope: context.scope)
            ledger = current
            guard current.enabled else { status = "当前连接的本机告警通知已关闭"; return }
            let caps = try await freshCapabilities(context)
            guard AlertNotificationReadiness.isReady(caps.alertMonitor, now: Date().timeIntervalSince1970) else { status = "告警后台未就绪、状态过期或时钟偏差，本机通知暂停"; return }
            let client = ManagementClient(node: context.node)
            let batch = try await AlertNotificationReader.collect(trackedIDs: current.trackedIDs, list: { before in
                var params: [String: RPCValue] = ["limit": .int(200), "active_only": .bool(true)]
                if let before { params["before"] = .int(before) }
                return try await client.call("alerts.list", params)
            }, get: { id in try await client.call("alerts.get", ["incident_id": .string(id)]) })
            let after = try await freshCapabilities(context)
            guard AlertNotificationReadiness.isReady(after.alertMonitor, now: Date().timeIntervalSince1970) else { status = "采集期间告警后台状态变化，本机通知暂停"; return }
            try check(context)
            var next = current
            try next.observe(active: batch.active, checked: batch.checked, now: Date().timeIntervalSince1970)
            try await save(next, replacing: previous)
            try check(context)
            ledger = next; status = next.pending.isEmpty ? "已核对当前告警，无待发送通知" : "正在发送新告警或恢复通知"
            guard await systemAllowsNotifications() else { status = "系统权限不允许通知，已保留当前观察"; return }
            try check(context)
            for notice in next.pending.prefix(5) { try await deliver(notice.id, context: context) }
            try check(context)
            error = nil
        } catch is CancellationError {
            if !disabling { status = "本机通知监控已停止" }
        } catch {
            if !disabling && !closing {
                self.error = error.localizedDescription
                status = "通知观察未完成，保留原状态"
            }
        }
    }
    private func deliver(_ id: String, context: Context) async throws {
        try check(context)
        guard await systemAllowsNotifications() else { return }
        try check(context)
        guard let current = try await read(context.scope), current.enabled, current.pending.contains(where: { $0.id == id }) else { return }
        try check(context)
        try await AlertNotificationDispatcher.deliver(id: id, current: current, persist: { next, previous in
            try await self.save(next, replacing: previous)
        }, publish: { next in
            guard !self.closing, let token = try? self.work.token(), token == context.workToken,
                  (try? self.context().scope) == context.scope else { return }
            self.ledger = next
        }, send: { notice in
            try self.check(context)
            let caps = try await self.freshCapabilities(context)
            guard AlertNotificationReadiness.isReady(caps.alertMonitor, now: Date().timeIntervalSince1970) else { throw ValidationError("发送前告警后台状态未知或过期，未提示本次通知") }
            guard await self.systemAllowsNotifications() else { throw ValidationError("系统权限已变化，未发送本次通知") }
            try self.check(context)
            let content = UNMutableNotificationContent()
            content.title = notice.title; content.body = notice.body
            content.userInfo = ["scope": context.scope.key, "notice_id": notice.id]
            try await UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: notice.id, content: content, trigger: nil))
        })
        try check(context)
        status = "系统已受理通知；是否展示由系统通知设置决定"
    }
    func canPresent(scopeKey: String, noticeID: String) -> Bool {
        guard enabledForCurrentConnection, ledger?.scope.key == scopeKey else { return false }
        return ledger?.notices.contains(where: { $0.id == noticeID && [.attempting, .sent].contains($0.state) }) == true
    }
    func openNotification(scopeKey: String, noticeID: String) {
        guard let store else { return }
        if !canPresent(scopeKey: scopeKey, noticeID: noticeID) { store.message = "此通知的原连接或发送状态尚未核对，请在告警页读取原记录。" }
        store.page = AppPage.alerts.rawValue; store.openManagementWindow?()
        NSApp.activate(ignoringOtherApps: true)
    }
}

struct AlertNotificationSettingsView: View {
    @ObservedObject var controller: AlertNotificationController
    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(controller.status)
            Text("默认关闭，仅为当前管理连接及认证身份启用；首轮建立起点，不补发已有告警。只提示观察到的新活跃告警及已核对的恢复，未采样期间短暂发生又关闭的告警请查协调端历史。").font(.caption).foregroundStyle(.secondary)
            HStack {
                if controller.ledger?.enabled == true {
                    Button("关闭本机通知") { Task { await controller.setEnabled(false) } }.disabled(controller.disabling)
                } else {
                    Button("授权并启用本机通知") { Task { await controller.setEnabled(true) } }.disabled(!controller.supported || controller.busy || controller.disabling)
                }
                Button("重新检查") { Task { await controller.refresh() } }.disabled(controller.busy || controller.disabling)
                if controller.busy || controller.disabling { ProgressView().controlSize(.small) }
            }
            Text(controller.permission).font(.caption)
            if !controller.supported { Text("当前协调组件尚未提供告警协议，不能启用本机通知；未收到通知不代表没有故障。").font(.caption).foregroundStyle(.secondary) }
            if let ledger = controller.ledger {
                let uncertain = ledger.notices.filter { [.attempting, .failed].contains($0.state) }.count
                Text("本机保留 \(ledger.notices.count)条发送记录，待核对 \(uncertain)条。发送结果未确认时不自动重发，请结合系统通知中心和原告警核对。").font(.caption)
            }
            if let error = controller.error { Text(error).font(.caption).foregroundStyle(.orange).textSelection(.enabled) }
            Text("通知只显示固定指标和状态，不含地址、模型名称或业务正文。Mac退出后停止本机通知采集，协调端继续记录告警。").font(.caption).foregroundStyle(.secondary)
        }.frame(maxWidth: .infinity, alignment: .leading)
    }
}
