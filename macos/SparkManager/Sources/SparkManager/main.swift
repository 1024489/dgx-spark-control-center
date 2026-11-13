import SwiftUI
import AppKit
import SparkCore

struct SparkManagerApp: App {
    @StateObject private var store: AppStore
    @NSApplicationDelegateAdaptor(SparkApplicationDelegate.self) private var delegate
    @AppStorage("appearance") private var appearance = AppAppearance.system.rawValue
    @AppStorage("menuBarEnabled") private var menuBarEnabled = true
    private let preferences: UserDefaults
    init() {
        let dataDirectory: URL
        do {
            #if DEBUG
            dataDirectory = try AcceptanceWorkspace.resolve(arguments: CommandLine.arguments, defaultDirectory: AppStore.defaultDirectory)
            #else
            guard !AcceptanceWorkspace.isRequested(arguments: CommandLine.arguments) else { throw ValidationError("正式构建不提供隔离验收入口") }
            dataDirectory = AppStore.defaultDirectory
            #endif
        } catch { fatalError("拒绝启动验收：" + error.localizedDescription) }
        do { preferences = try AcceptanceWorkspace.preferences(directory: dataDirectory, defaultDirectory: AppStore.defaultDirectory) }
        catch { fatalError("拒绝启动验收偏好：" + error.localizedDescription) }
        _appearance = AppStorage(wrappedValue: AppAppearance.system.rawValue, "appearance", store: preferences)
        _menuBarEnabled = AppStorage(wrappedValue: true, "menuBarEnabled", store: preferences)
        let value = AppStore(directory: dataDirectory); _store = StateObject(wrappedValue: value)
        delegate.store = value; value.startMonitoring()
    }
    var body: some Scene {
        Window("Spark 管理中心", id: "management") {
            ContentView().environmentObject(store).defaultAppStorage(preferences).preferredColorScheme(AppAppearance(rawValue: appearance)?.scheme)
        }.commands { SparkCommands(store: store) }
        MenuBarExtra(isInserted: $menuBarEnabled) {
            SparkMenuBarView().environmentObject(store).preferredColorScheme(AppAppearance(rawValue: appearance)?.scheme)
        } label: { SparkMenuBarLabel().environmentObject(store) }.menuBarExtraStyle(.window)
        Settings { SparkSettingsView().environmentObject(store).defaultAppStorage(preferences) }
    }
}

SparkManagerApp.main()
