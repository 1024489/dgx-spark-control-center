import SwiftUI
import Combine
import SparkCore

// 通过类型别名选择属性包装器，兼容未附带 SwiftUI 宏插件的命令行 SDK。
private typealias ViewState<Value> = SwiftUI.State<Value>

private enum DeviceGroupFilter: Hashable { case all, ungrouped, named(String) }

private func number(_ value: Double?, suffix: String = "", digits: Int = 1) -> String {
    guard let value, value.isFinite else { return "未知" }
    return value.formatted(.number.precision(.fractionLength(digits))) + suffix
}
private func gib(_ value: Double?) -> String { number(value.map { $0 / 1_073_741_824 }, suffix: " GiB") }
private func compactGiB(_ value: Double?) -> String {
    guard let value, value.isFinite else { return "未知" }
    return (value / 1_073_741_824).formatted(.number.precision(.fractionLength(0)).grouping(.never))
}

struct ContentView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.openWindow) private var openWindow
    private var page: String { store.page }
    @ViewState private var showEditor = false
    @ViewState private var editingNode: NodeConnection?
    @ViewState private var removingNode: NodeConnection?
    @ViewState private var showSSHImport = false
    @ViewState private var inspectingNode: NodeConnection?
    @ViewState private var deviceGroup = DeviceGroupFilter.all

    var body: some View {
        NavigationSplitView {
            List(selection: $store.page) {
                ForEach(AppPage.allCases) { item in Label(item.rawValue, systemImage: item.symbol).tag(item.rawValue) }
                Section("开发进度") { Label("完整管控模块开发中", systemImage: "hammer").foregroundStyle(.secondary) }
            }
            .navigationTitle("Spark 管理中心")
            .safeAreaInset(edge: .bottom) { Text("开发构建 · 配置与诊断").font(.caption).foregroundStyle(.secondary).padding() }
        } detail: {
            ScrollView {
                VStack(alignment: .leading, spacing: 22) {
                    HStack {
                        VStack(alignment: .leading) { Text(page).font(.largeTitle.bold()); Text("设备状态来自 SSH 实时采样；未接入的管控能力持续开发。").foregroundStyle(.secondary) }
                        Spacer()
                        if store.refreshing { ProgressView().controlSize(.small) }
                        Button { Task { await store.refresh(force: true); await store.refreshControl(); if page == "模型资产" { await store.refreshInventory() } } } label: { Label("刷新", systemImage: "arrow.clockwise") }.disabled(store.refreshing || store.controlRefreshing || store.inventoryRefreshing)
                    }
                    if let message = store.message { Text(message).foregroundStyle(.orange).textSelection(.enabled) }
                    if let selection = store.searchSelection {
                        HStack {
                            Text((store.searchDocuments().contains(where: { $0.id == selection.id }) ? "已定位：" : "当前目录未找到原对象：") + selection.kind.title + " · " + selection.title).font(.callout).lineLimit(2)
                            Spacer(); Button("显示全部") { store.clearSearchSelection() }
                        }
                    }
                    SubmissionRecoveryView(showsGlobalNotice: true).environmentObject(store)
                    if store.isAcceptanceWorkspace { Text("隔离验收 · 当前使用独立数据目录").font(.headline).foregroundStyle(.orange) }
                    if page == "连接设置" { connections }
                    else if page == "运行模式" { ModeListView().environmentObject(store).id(store.controlGeneration) }
                    else if page == "任务中心" { TaskListView().environmentObject(store).id(store.controlGeneration) }
                    else if page == "服务目录" { ServiceCatalogView().environmentObject(store) }
                    else if page == "模型资产" { ModelInventoryView().environmentObject(store).id(store.controlGeneration) }
                    else if page == "API用量" { APIUsageView().environmentObject(store).id(store.controlGeneration) }
                    else if page == "设备资源" { overview; ResourceHistoryView() }
                    else if page == "告警与诊断" { AlertConsoleView().environmentObject(store).id(store.controlGeneration) }
                    else if page == "存储与备份" { StorageConsoleView().environmentObject(store).id(store.controlGeneration) }
                    else if page == "维护与更新" { MaintenanceView().id(store.controlGeneration) }
                    else { overview }
                }.padding(28)
            }
            .background(Color(nsColor: .windowBackgroundColor))
            .toolbar {
                Button { store.searchPresented = true } label: { Label("全局搜索", systemImage: "magnifyingglass") }
                Button { showEditor = true } label: { Label("添加设备", systemImage: "plus") }
            }
        }
        .frame(minWidth: 1080, minHeight: 720)
        .onAppear { store.openManagementWindow = { openWindow(id: "management") } }
        .sheet(isPresented: $showEditor) { ConnectionEditor().environmentObject(store) }
        .sheet(isPresented: $store.searchPresented) { GlobalSearchView().environmentObject(store) }
        .sheet(item: $editingNode) { node in ConnectionEditor(editing: node).environmentObject(store) }
        .sheet(isPresented: $showSSHImport) { SSHImportView().environmentObject(store) }
        .sheet(item: $inspectingNode) { node in HostFingerprintView(node: node).environmentObject(store) }
        .confirmationDialog("移除设备登记", isPresented: Binding(get: { removingNode != nil }, set: { if !$0 { removingNode = nil } }), presenting: removingNode) { node in
            Button("移除“" + node.label + "”的登记", role: .destructive) {
                do { try store.save(store.config.removingNode(node)) }
                catch { store.message = error.localizedDescription }
                removingNode = nil
            }
            Button("取消", role: .cancel) { removingNode = nil }
        } message: { node in
            Text("仅移除这台Mac保存的“" + node.label + "”连接；设备上的模型和服务继续运行。若移除的是当前协调节点，需要重新选择协调连接。")
        }
    }

    var overview: some View {
        VStack(alignment: .leading, spacing: 20) {
            HStack(spacing: 16) {
                summary("登记设备", "\(store.config.nodes.count)", "server.rack")
                summary("采样新鲜", "\(store.config.nodes.filter { store.readings[$0.id]?.health(at: Date()) == .fresh }.count)", "waveform.path.ecg")
                summary("管理服务", store.capabilities == nil ? "未连接" : (store.capabilities?.executeModes == true ? "已接管执行" : "配置与诊断"), "lock.shield")
                summary("运行模式", overviewModeText, overviewModeSymbol)
            }
            if let activity = ModeSwitchActivity.latest(from: store.tasks), activity.isActive {
                HStack(spacing: 10) {
                    ProgressView().controlSize(.small)
                    Text("模式切换中 · " + (store.modes.first(where: { $0.id == activity.modeID })?.name ?? activity.modeID) + " · " + activity.phaseText + "；详情见运行模式页。").font(.body).textSelection(.enabled)
                }.padding(12).frame(maxWidth: .infinity, alignment: .leading).background(.orange.opacity(0.12), in: RoundedRectangle(cornerRadius: 10)).accessibilityIdentifier("overview.mode.switching")
            }
            if store.config.nodes.isEmpty {
                ContentUnavailableView { Label("添加你的 Spark", systemImage: "network") } description: { Text("导入现有只读连接配置，或添加设备。连接密钥继续由系统 SSH 管理。") } actions: { Button("导入连接配置") { store.importConfig() } }
            }
            LazyVGrid(columns: [GridItem(.adaptive(minimum: 460), spacing: 18)], spacing: 18) {
                ForEach(store.config.nodes.filter { store.matchesSearch(.device, objectId: $0.id) }) { node in NodeCard(node: node, reading: store.readings[node.id], sampling: store.samplingStates[node.id]) }
            }
        }
    }
    private var overviewModeText: String {
        if let activity = ModeSwitchActivity.latest(from: store.tasks), activity.isActive { return "切换中" }
        guard let current = ModeApplicationStatus.latest(from: store.tasks) else { return store.capabilities == nil ? "—" : "未知" }
        let name = store.modes.first(where: { $0.id == current.modeID })?.name ?? current.modeID
        return name + " · 修订" + String(current.revision)
    }
    private var overviewModeSymbol: String {
        if let activity = ModeSwitchActivity.latest(from: store.tasks), activity.isActive { return "arrow.triangle.2.circlepath" }
        return ModeApplicationStatus.latest(from: store.tasks) == nil ? "questionmark.circle" : "rectangle.3.group"
    }
    func summary(_ title: String, _ value: String, _ symbol: String) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Label(title, systemImage: symbol).font(.body).foregroundStyle(.secondary)
            Text(value).font(.title.bold()).lineLimit(1).minimumScaleFactor(0.7)
        }.frame(maxWidth: .infinity, alignment: .leading).padding(18).background(.background, in: RoundedRectangle(cornerRadius: 14))
    }
    var connections: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack { Button("导入现有 JSON 配置") { store.importConfig() }; Button("从SSH配置导入…") { showSSHImport = true }; Button("添加设备") { showEditor = true }; Button("重新载入登记") { store.reloadConnections() } }
            Picker("设备分组", selection: $deviceGroup) {
                Text("全部设备").tag(DeviceGroupFilter.all)
                Text("未分组").tag(DeviceGroupFilter.ungrouped)
                ForEach(store.config.groups, id: \.self) { group in Text(group).tag(DeviceGroupFilter.named(group)) }
            }.frame(maxWidth: 440)
            Picker("管理协调节点", selection: Binding(get: { store.config.controllerNodeId ?? "" }, set: { selected in
                var proposed = store.config; proposed.controllerNodeId = selected.isEmpty ? nil : selected
                do { try store.save(proposed) } catch { store.message = error.localizedDescription }
            })) {
                Text("请选择").tag("")
                ForEach(store.config.nodes) { node in Text(node.label).tag(node.id) }
            }.frame(maxWidth: 440)
            if let caps = store.capabilities { Text("管理服务 \(caps.serverVersion) · \(caps.role) · \(caps.identity)").font(.callout) }
            if let error = store.controlError { Text(error).foregroundStyle(.orange) }
            Text("仅保存连接参数和密钥文件引用，不复制私钥。初次连接的主机指纹需要事先核对；移除登记不会卸载设备上的服务。").foregroundStyle(.secondary)
            ForEach(filteredConnections) { node in
                HStack {
                    VStack(alignment: .leading) { Text(node.label).font(.headline); Text("\(node.user)@\(node.host):\(node.sshPort) · \(node.group ?? "未分组") · \(node.probes.count) 个 GET 探针").font(.caption).foregroundStyle(.secondary) }
                    Spacer()
                    Button("主机指纹") { inspectingNode = node }
                    Button("编辑") { editingNode = node }
                    Button("移除登记", role: .destructive) { removingNode = node }
                }.padding().background(.background, in: RoundedRectangle(cornerRadius: 12))
            }
        }
        .onChange(of: store.config.groups) { _, groups in
            if case .named(let group) = deviceGroup, !groups.contains(group) { deviceGroup = .all }
        }
    }
    private var filteredConnections: [NodeConnection] {
        store.config.nodes.filter { node in
            switch deviceGroup { case .all: return true; case .ungrouped: return node.group == nil; case .named(let group): return node.group == group }
        }
    }
}

struct NodeCard: View {
    let node: NodeConnection
    let reading: NodeReading?
    var sampling: SamplingState?
    var health: SampleHealth { reading?.health(at: Date()) ?? .unknown }
    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack { Label(node.label, systemImage: "desktopcomputer").font(.title3.bold()); Spacer(); Text(reading == nil ? "等待采样" : health.rawValue).font(.callout.bold()).foregroundStyle(health == .fresh ? .green : .orange).frame(minWidth: 64, alignment: .trailing) }
            if let group = node.group { Text(group).font(.caption).foregroundStyle(.secondary) }
            if let error = reading?.error { Text("上次采样：" + error).font(.callout).foregroundStyle(.orange) }
            Text(samplingStatusLine).font(.callout).foregroundStyle(.secondary).frame(minHeight: 20, alignment: .leading)
            if let sampling, sampling.failures > 0 && sampling.inFlight != true {
                let next = Date().addingTimeInterval(max(0, sampling.nextAttemptUptime-ProcessInfo.processInfo.systemUptime))
                Text("连续失败\(sampling.failures)次 · 最早重试 " + next.formatted(date: .omitted, time: .standard)).font(.callout).foregroundStyle(.secondary)
            }
            if reading?.error == nil, health == .stale || health == .unknown, reading != nil {
                Text("采样时间缺失、过期或与本机时钟不一致；以下为上次收到的数据。").font(.callout).foregroundStyle(.orange)
            }
            if let s = reading?.sample {
                cockpitStats(s)
                Divider()
                ForEach(s.services) { service in
                    HStack(alignment: .top) {
                        Image(systemName: service.healthy ? "checkmark.circle.fill" : "questionmark.circle").foregroundStyle(service.healthy ? .green : .orange)
                        VStack(alignment: .leading, spacing: 3) {
                            Text(service.name)
                            if service.healthy { Text("运行 \(number(service.numRequestsRunning, digits: 0)) · 等待 \(number(service.numRequestsWaiting, digits: 0))").font(.callout).foregroundStyle(.secondary) }
                            else { Text("探针未通过；请结合实际模式核对").font(.callout).foregroundStyle(.secondary) }
                        }
                    }
                }
                ForEach(s.resources.errors.keys.sorted(), id: \.self) { key in Text(s.resources.errors[key] ?? "").font(.callout).foregroundStyle(.orange) }
            }
            if let time = reading?.receivedAt { Text("最后收到采样 \(time.formatted(date: .omitted, time: .standard))").font(.callout).foregroundStyle(.secondary) }
            else { Text("尚无成功采样").font(.callout).foregroundStyle(.secondary) }
        }
        .frame(maxWidth: .infinity, alignment: .leading).padding(22)
        .background(.background, in: RoundedRectangle(cornerRadius: 16))
        .overlay(RoundedRectangle(cornerRadius: 16).stroke(.quaternary))
    }
    private var samplingStatusLine: String {
        if sampling?.inFlight == true { return "正在进行只读采样…" }
        if let sampling, sampling.failures > 0 { return "连续失败\(sampling.failures)次,自动重试中" }
        return " "
    }
    @ViewBuilder private func cockpitStats(_ s: DeviceSample) -> some View {
        let cpu: Double? = reading?.cpuPercent
        let gpu: Double? = s.resources.gpu?.utilizationPercent
        let memUsed: String = compactGiB(s.memory.used)
        let memTotal: String = compactGiB(s.memory.total)
        let memPct: Double? = {
            guard let used = s.memory.used, let total = s.memory.total, total > 0 else { return nil }
            return used / total * 100
        }()
        let diskFree: String = compactGiB(s.resources.disk?.free)
        let diskTotal: String = compactGiB(s.resources.disk?.total)
        let diskPct: Double? = Self.diskUsedPercent(free: s.resources.disk?.free, total: s.resources.disk?.total)
        VStack(alignment: .leading, spacing: 16) {
            HStack(spacing: 16) {
                cockpitGauge("CPU", cpu, max: 100, text: number(cpu, suffix: "%", digits: 0))
                cockpitGauge("GPU", gpu, max: 100, text: number(gpu, suffix: "%", digits: 0))
                cockpitGauge("内存", memPct, max: 100, text: memUsed + "/" + memTotal + " GiB")
                cockpitGauge("磁盘", diskPct, max: 100, text: diskFree + "/" + diskTotal + " GiB")
            }
            HStack(spacing: 16) {
                metric("GPU 温度", number(s.resources.gpu?.temperatureC, suffix: " °C", digits: 0))
                metric("GPU 功耗", number(s.resources.gpu?.powerW, suffix: " W", digits: 0))
                metric("Swap 使用", gib(s.memory.swapUsed))
                metric("网络", networkSummary(reading))
            }
            if let summary = topInterfaceSummary(reading) {
                Text(summary).font(.callout.monospacedDigit()).foregroundStyle(.secondary).lineLimit(1).minimumScaleFactor(0.6).frame(maxWidth: .infinity, alignment: .leading)
            }
        }
    }
    private static func diskUsedPercent(free: Double?, total: Double?) -> Double? {
        guard let free, let total, total > 0 else { return nil }
        return (1.0 - free / total) * 100
    }
    private func loadTint(_ pct: Double?, max: Double) -> Color {
        guard let pct else { return .secondary }
        let ratio = max > 0 ? pct / max : 0
        if ratio >= 0.9 { return .red }
        if ratio >= 0.7 { return .orange }
        return .green
    }
    private func cockpitGauge(_ title: String, _ pct: Double?, max: Double, text: String) -> some View {
        let ratio: Double? = pct.map { value in
            guard max > 0 else { return 0 }
            let unit = value / max
            return unit < 0 ? 0 : (unit > 1 ? 1 : unit)
        }
        return VStack(spacing: 7) {
            ZStack {
                Circle().trim(from: 0, to: 1).stroke(.quaternary, style: StrokeStyle(lineWidth: 9, lineCap: .round)).rotationEffect(.degrees(-135))
                Circle().trim(from: 0, to: ratio ?? 0)
                    .stroke(loadTint(pct, max: max), style: StrokeStyle(lineWidth: 9, lineCap: .round))
                    .rotationEffect(.degrees(-135))
                Text(ratio.map { String(format: "%.0f%%", $0 * 100) } ?? "—")
                    .font(.system(size: 17, weight: .bold, design: .rounded)).monospacedDigit().minimumScaleFactor(0.6)
            }.frame(width: 84, height: 84)
            Text(title).font(.body.weight(.semibold))
            Text(text).font(.callout.monospacedDigit()).foregroundStyle(.secondary).lineLimit(1).minimumScaleFactor(0.8).frame(maxWidth: .infinity)
        }.frame(maxWidth: .infinity).accessibilityElement().accessibilityLabel("\(title) " + text)
    }
    private func topInterfaceSummary(_ reading: NodeReading?) -> String? {
        guard let sample = reading?.sample, let interfaces = sample.resources.network, !interfaces.isEmpty else { return nil }
        let names: [String] = Array(interfaces.keys.sorted().filter { reading?.networkRates[$0] != nil }.prefix(2))
        guard !names.isEmpty else { return nil }
        var parts: [String] = []
        for name in names {
            if let rate = reading?.networkRates[name] {
                let rx: Double = rate.rxBytesPerSecond / 1_048_576
                let tx: Double = rate.txBytesPerSecond / 1_048_576
                parts.append(name + " 收" + number(rx, digits: 1) + "/发" + number(tx, digits: 1))
            }
        }
        return parts.joined(separator: " · ")
    }
    private func networkSummary(_ reading: NodeReading?) -> String {
        guard let rates = reading?.networkRates, !rates.isEmpty else { return "—" }
        let rx = rates.values.reduce(0) { $0 + $1.rxBytesPerSecond } / 1_048_576
        let tx = rates.values.reduce(0) { $0 + $1.txBytesPerSecond } / 1_048_576
        return "收 " + number(rx, digits: 1) + " · 发 " + number(tx, digits: 1) + " MiB/s"
    }
    func metric(_ title: String, _ value: String) -> some View {
        VStack(alignment: .leading, spacing: 5) { Text(title).font(.callout).foregroundStyle(.secondary); Text(value).font(.title3.monospacedDigit()) }.frame(maxWidth: .infinity, alignment: .leading)
    }
}
