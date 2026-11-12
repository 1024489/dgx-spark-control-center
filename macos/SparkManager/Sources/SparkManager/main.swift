import SwiftUI
import AppKit
import SparkCore

struct SparkManagerApp: App {
    @StateObject private var store = AppStore()
    var body: some Scene {
        WindowGroup { ContentView().environmentObject(store) }
        Settings { ContentView().environmentObject(store) }
    }
}

SparkManagerApp.main()
