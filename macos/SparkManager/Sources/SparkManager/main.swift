import SwiftUI
import AppKit
import SparkCore

struct SparkManagerApp: App {
    @StateObject private var store: AppStore
    @NSApplicationDelegateAdaptor(SparkApplicationDelegate.self) private var delegate
    @AppStorage("appearance") private var appearance = AppAppearance.system.rawValue
    @AppStorage("menuBarEnabled") private var menuBarEnabled = true
    init() {
        let value = AppStore(); _store = StateObject(wrappedValue: value)
        delegate.store = value; value.startMonitoring()
    }
    var body: some Scene {
        Window("Spark 管理中心", id: "management") {
            ContentView().environmentObject(store).preferredColorScheme(AppAppearance(rawValue: appearance)?.scheme)
        }.commands { SparkCommands(store: store) }
        MenuBarExtra(isInserted: $menuBarEnabled) {
            SparkMenuBarView().environmentObject(store).preferredColorScheme(AppAppearance(rawValue: appearance)?.scheme)
        } label: { SparkMenuBarLabel().environmentObject(store) }.menuBarExtraStyle(.window)
        Settings { SparkSettingsView().environmentObject(store) }
    }
}

SparkManagerApp.main()
