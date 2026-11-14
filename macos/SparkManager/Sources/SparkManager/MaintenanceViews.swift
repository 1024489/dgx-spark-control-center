import SwiftUI
import AppKit

private typealias MaintenanceState<Value> = SwiftUI.State<Value>

struct MaintenanceView: View {
    @MaintenanceState private var launchError: String?
    @MaintenanceState private var launching = false

    var body: some View {
        VStack(alignment: .leading, spacing: 20) {
            SystemSnapshotConsoleView()
            GroupBox("官方系统更新") {
                VStack(alignment: .leading, spacing: 12) {
                    Text("通过NVIDIA Sync选择实际设备，再打开DGX Dashboard检查更新。更新权限和可用版本以该设备的官方工作台为准。")
                    Button(launching ? "正在打开NVIDIA Sync…" : "打开NVIDIA Sync") { openSync() }
                        .disabled(launching).accessibilityIdentifier("maintenance.open-sync")
                    Link("DGX Dashboard访问说明", destination: URL(string: "https://docs.nvidia.com/dgx/dgx-spark/dgx-dashboard.html")!)
                    Link("系统与组件更新指南", destination: URL(string: "https://docs.nvidia.com/dgx/dgx-spark/os-and-component-update.html")!)
                    Text("更新指南适用于Founders Edition；其他厂商设备请核对对应厂商流程。系统更新可能重启设备，打开工作台不表示已完成排空、更新或恢复。")
                        .font(.caption).foregroundStyle(.secondary)
                    if let launchError { Text(launchError).foregroundStyle(.orange).textSelection(.enabled) }
                }.frame(maxWidth: .infinity, alignment: .leading).padding(8)
            }
            GroupBox("备份与系统恢复") {
                VStack(alignment: .leading, spacing: 12) {
                    Text("管理配置备份只覆盖管理数据库与必要配置，不包含系统镜像、模型权重或业务数据。维护前需另外准备并核验相应备份。")
                    Link("官方系统修复说明", destination: URL(string: "https://docs.nvidia.com/dgx/dgx-spark/boot-repair.html")!)
                    Link("官方系统恢复说明", destination: URL(string: "https://docs.nvidia.com/dgx/dgx-spark/system-recovery.html")!)
                }.frame(maxWidth: .infinity, alignment: .leading).padding(8)
            }
            GroupBox("本应用维护状态") {
                Text("尚未接管系统更新、重启或关机。系统版本记录见上方快照，可用更新以设备官方工作台为准。维护后仍需核对启动身份和业务入口；设备不可达不能作为已关机或恢复成功的证据。")
                    .frame(maxWidth: .infinity, alignment: .leading).padding(8)
            }
        }
    }

    private func openSync() {
        launchError = nil
        guard let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.nvidia.nvidia-sync") else {
            launchError = "未找到已安装的NVIDIA Sync，请先按官方访问说明配置工作台。"
            return
        }
        launching = true
        NSWorkspace.shared.openApplication(at: url, configuration: NSWorkspace.OpenConfiguration()) { _, error in
            Task { @MainActor in
                launching = false
                if let error { launchError = "NVIDIA Sync未能打开：" + error.localizedDescription }
            }
        }
    }
}
