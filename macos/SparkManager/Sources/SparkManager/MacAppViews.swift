import SwiftUI
import AppKit
import UserNotifications
import SparkCore

enum AppPage: String, CaseIterable, Identifiable {
    case overview = "运行总览", resources = "设备资源", models = "模型资产", services = "服务目录"
    case modes = "运行模式", tasks = "任务中心", usage = "API用量", connections = "连接设置", alerts = "告警与诊断", storage = "存储与备份", maintenance = "维护与更新"
    var id: String { rawValue }
    var symbol: String {
        switch self {
        case .overview: return "square.grid.2x2"
        case .resources: return "desktopcomputer"
        case .models: return "cube.transparent"
        case .services: return "square.stack.3d.up"
        case .modes: return "rectangle.3.group"
        case .tasks: return "checklist"
        case .usage: return "chart.bar.xaxis"
        case .connections: return "network"
        case .alerts: return "bell.badge"
        case .storage: return "externaldrive"
        case .maintenance: return "wrench.and.screwdriver"
        }
    }
    var shortcut: String? {
        guard let index = Self.allCases.firstIndex(of: self), index < 10 else { return nil }
        return String((index + 1) % 10)
    }
}

enum AppAppearance: String, CaseIterable {
    case system, light, dark
    var title: String { self == .system ? "跟随系统" : self == .light ? "浅色" : "深色" }
    var scheme: ColorScheme? { self == .system ? nil : self == .light ? .light : .dark }
}

@MainActor
final class SparkApplicationDelegate: NSObject, NSApplicationDelegate {
    weak var store: AppStore?
    private var terminating = false
    func applicationDidFinishLaunching(_ notification: Notification) { UNUserNotificationCenter.current().delegate = self }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard let store else { return .terminateNow }
        guard !terminating else { return .terminateLater }
        terminating = true
        Task {
            await store.shutdownMonitoring()
            sender.reply(toApplicationShouldTerminate: true)
        }
        return .terminateLater
    }
    func applicationWillTerminate(_ notification: Notification) { store?.stopMonitoring() }
}

extension SparkApplicationDelegate: UNUserNotificationCenterDelegate {
    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification, withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        let scope = notification.request.content.userInfo["scope"] as? String ?? ""
        let id = notification.request.content.userInfo["notice_id"] as? String ?? ""
        Task { @MainActor [weak self] in
            completionHandler(self?.store?.alertNotifications.canPresent(scopeKey: scope, noticeID: id) == true ? [.banner, .list] : [])
        }
    }
    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse, withCompletionHandler completionHandler: @escaping () -> Void) {
        let scope = response.notification.request.content.userInfo["scope"] as? String ?? ""
        let id = response.notification.request.content.userInfo["notice_id"] as? String ?? ""
        Task { @MainActor [weak self] in self?.store?.alertNotifications.openNotification(scopeKey: scope, noticeID: id); completionHandler() }
    }
}

struct SparkCommands: Commands {
    @ObservedObject var store: AppStore
    @Environment(\.openWindow) private var openWindow
    var body: some Commands {
        CommandMenu("前往") {
            Button("全局搜索…") { store.searchPresented = true; openWindow(id: "management"); NSApp.activate(ignoringOtherApps: true) }
                .keyboardShortcut("k", modifiers: .command)
            Divider()
            ForEach(AppPage.allCases) { page in
                if let shortcut = page.shortcut {
                    Button(page.rawValue) { show(page) }.keyboardShortcut(KeyEquivalent(Character(shortcut)), modifiers: .command)
                } else {
                    Button(page.rawValue) { show(page) }
                }
            }
            Divider()
            Button("刷新设备与管理状态") { Task { await store.refresh(force: true); await store.refreshControl() } }
                .keyboardShortcut("r", modifiers: .command).disabled(store.refreshing || store.controlRefreshing)
        }
    }
    private func show(_ page: AppPage) {
        store.page = page.rawValue; openWindow(id: "management")
        NSApp.activate(ignoringOtherApps: true)
    }
}

struct SparkMenuBarView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.openWindow) private var openWindow
    var body: some View {
        TimelineView(.periodic(from: Date(), by: 10)) { context in
            VStack(alignment: .leading, spacing: 14) {
                Text("Spark 管理中心").font(.headline)
                Text("采样新鲜 \(fresh(at: context.date))/\(store.config.nodes.count)").font(.title3.monospacedDigit())
                Text("仅反映资源采样；服务与业务可用性请在管理窗口核对。").font(.caption).foregroundStyle(.secondary)
                if store.config.nodes.isEmpty { Text("尚未登记设备").foregroundStyle(.secondary) }
                ScrollView {
                    VStack(alignment: .leading, spacing: 12) {
                        ForEach(store.config.nodes) { node in
                            HStack(alignment: .top) {
                                VStack(alignment: .leading, spacing: 3) {
                                    Text(node.label).font(.subheadline).lineLimit(1).help(node.label)
                                    if let date = store.readings[node.id]?.receivedAt { Text("收到采样 " + date.formatted(date: .omitted, time: .standard)).font(.caption).foregroundStyle(.secondary) }
                                }
                                Spacer()
                                Text(store.readings[node.id]?.health(at: context.date).rawValue ?? "等待采样")
                                    .foregroundStyle(store.readings[node.id]?.health(at: context.date) == .fresh ? .primary : .secondary)
                            }
                        }
                    }
                }.frame(height: min(320, CGFloat(store.config.nodes.count)*52))
                Divider()
                HStack { Button("设备资源") { show(.resources) }; Button("任务中心") { show(.tasks) }; Button("连接设置") { show(.connections) } }
                Button("全局搜索…") { store.searchPresented = true; openWindow(id: "management"); NSApp.activate(ignoringOtherApps: true) }
                HStack {
                    Button("立即刷新") { Task { await store.refresh(force: true); await store.refreshControl() } }.disabled(store.refreshing || store.controlRefreshing)
                    SettingsLink { Text("设置…") }
                    Spacer()
                    Button("退出") { NSApp.terminate(nil) }
                }
            }.padding(18).frame(width: 380)
        }
    }
    private func fresh(at date: Date) -> Int { store.config.nodes.filter { store.readings[$0.id]?.health(at: date) == .fresh }.count }
    private func show(_ page: AppPage) {
        store.page = page.rawValue; openWindow(id: "management")
        NSApp.activate(ignoringOtherApps: true)
    }
}

struct SparkMenuBarLabel: View {
    @EnvironmentObject var store: AppStore
    var body: some View {
        Label("Spark \(store.menuBarFreshCount)/\(store.config.nodes.count)", systemImage: "server.rack")
            .accessibilityLabel("Spark资源采样新鲜\(store.menuBarFreshCount)台，共登记\(store.config.nodes.count)台")
    }
}

struct SparkSettingsView: View {
    @EnvironmentObject var store: AppStore
    @AppStorage("appearance") private var appearance = AppAppearance.system.rawValue
    @AppStorage("menuBarEnabled") private var menuBarEnabled = true
    var body: some View {
        Form {
            Section("外观与入口") {
                Picker("应用外观", selection: $appearance) { ForEach(AppAppearance.allCases, id: \.rawValue) { option in Text(option.title).tag(option.rawValue) } }
                Toggle("显示菜单栏摘要", isOn: $menuBarEnabled)
            }
            Section("窗口与监控") {
                Text("关闭管理窗口后，应用继续运行并采样，可从菜单栏重新打开。退出应用停止本机监控，已受理的远端任务继续由协调服务处理。")
                Text("快捷键：⌘K全局搜索，⌘R刷新，⌘1至⌘9切换页面，⌘0存储与备份，⌘,打开设置，⌘Q退出。").font(.caption).foregroundStyle(.secondary)
            }
            Section("Mac告警通知") { AlertNotificationSettingsView(controller: store.alertNotifications) }
            Section("应用信息") {
                Text("版本 " + (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "未知") + " · 构建 " + (Bundle.main.infoDictionary?["CFBundleVersion"] as? String ?? "未知"))
            }
        }.formStyle(.grouped).padding(16).frame(width: 600, height: 650)
            .preferredColorScheme(AppAppearance(rawValue: appearance)?.scheme)
    }
}
