import SwiftUI
import Charts
import SparkCore

private typealias ResourceViewState<Value> = SwiftUI.State<Value>

private extension ResourceMetric {
    var title: String {
        switch self {
        case .cpuPercent: return "CPU利用率"
        case .gpuPercent: return "GPU利用率"
        case .memoryGiB: return "统一内存使用"
        case .swapGiB: return "Swap使用"
        case .temperatureC: return "GPU温度"
        case .powerW: return "GPU功耗"
        case .diskFreeGiB: return "磁盘剩余"
        case .diskTotalGiB: return "磁盘总量"
        case .rxMiBPerSecond: return "物理网卡接收合计"
        case .txMiBPerSecond: return "物理网卡发送合计"
        }
    }
    var unit: String {
        switch self {
        case .cpuPercent, .gpuPercent: return "%"
        case .memoryGiB, .swapGiB, .diskFreeGiB, .diskTotalGiB: return "GiB"
        case .temperatureC: return "°C"
        case .powerW: return "W"
        case .rxMiBPerSecond, .txMiBPerSecond: return "MiB/s"
        }
    }
}

struct ResourceHistoryView: View {
    @EnvironmentObject var store: AppStore
    @ResourceViewState private var nodeID = ""
    @ResourceViewState private var hours = 0.5
    @ResourceViewState private var metric = ResourceMetric.cpuPercent
    @ResourceViewState private var points: [ResourcePoint] = []
    @ResourceViewState private var from = Date()
    @ResourceViewState private var to = Date()
    @ResourceViewState private var loading = false
    @ResourceViewState private var error: String?
    @ResourceViewState private var session = UUID()
    private struct Request: Hashable { let node: NodeConnection?; let hours: Double; let revision: Int }
    private var node: NodeConnection? {
        let selected = store.searchSelection?.kind == .device ? store.searchSelection?.objectId : nodeID
        return store.config.nodes.first(where: { $0.id == selected }) ?? store.config.nodes.first
    }
    private var request: Request { Request(node: node, hours: hours, revision: store.resourceHistoryRevision) }
    private var plot: [ResourcePlotPoint] { ResourceSeries.plot(points, metric: metric) }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("本机观察历史").font(.title2.bold()).accessibilityAddTraits(.isHeader)
            Text("保存这台Mac实际收到的最近24小时资源采样。应用关闭、连接中断和未回报的指标保留缺口；这里不代表设备端连续历史。").foregroundStyle(.secondary)
            HStack {
                Picker("设备", selection: Binding(get: { node?.id ?? "" }, set: { nodeID = $0; if store.searchSelection?.kind == .device { store.clearSearchSelection() } })) {
                    ForEach(store.config.nodes) { node in Text(node.label).tag(node.id) }
                }.frame(maxWidth: 250)
                Picker("区间", selection: $hours) { Text("30分钟").tag(0.5); Text("2小时").tag(2.0); Text("24小时").tag(24.0) }.frame(maxWidth: 180)
                Picker("指标", selection: $metric) { ForEach(ResourceMetric.allCases) { item in Text(item.title).tag(item) } }.frame(maxWidth: 240)
                Button("读取历史") { Task { await load() } }.disabled(loading || node == nil)
            }
            if loading { ProgressView("正在读取本机观察记录…") }
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            if let error = store.resourceHistoryError { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            if let notice = store.resourceHistoryNotice { Text(notice).font(.caption).foregroundStyle(.orange) }
            if node == nil { Text("请先登记设备。").foregroundStyle(.secondary) }
            else if to > from {
                chart
                Text("\(from.formatted(date: .numeric, time: .standard)) 至 \(to.formatted(date: .numeric, time: .standard)) · \(metric.unit)").font(.caption).foregroundStyle(.secondary)
                Text("已观察 \(points.count) 个时间槽，此指标有效 \(plot.count) 个；时间为本机收到采样的时间，缺失值不计为零。").font(.caption).foregroundStyle(.secondary)
                if metric == .rxMiBPerSecond || metric == .txMiBPerSecond {
                    Text("合计连续启用且计数完整的物理网卡；启用集合变化、计数回退或采样间隔过长时保留未知。").font(.caption).foregroundStyle(.secondary)
                }
            }
        }
        .task(id: request) { await load() }
        .onDisappear { session = UUID() }
    }

    private var chart: some View {
        let values = plot
        let isolated = Set(Dictionary(grouping: values, by: \.segment).filter { $0.value.count == 1 }.keys)
        let upper = metric == .cpuPercent || metric == .gpuPercent ? 100 : max(1, (values.map(\.value).max() ?? 1) * 1.05)
        return Chart(values) { point in
            LineMark(x: .value("观察时间", Date(timeIntervalSince1970: point.time)), y: .value(metric.title, point.value), series: .value("连续片段", point.segment))
                .foregroundStyle(.blue).interpolationMethod(.linear)
            if isolated.contains(point.segment) {
                PointMark(x: .value("观察时间", Date(timeIntervalSince1970: point.time)), y: .value(metric.title, point.value)).foregroundStyle(.blue).symbolSize(20)
            }
        }
        .chartXScale(domain: from...to).chartYScale(domain: 0...upper).chartLegend(.hidden)
        .chartXAxis { AxisMarks(values: .automatic(desiredCount: 5)) }
        .frame(height: 230)
        .overlay { if values.isEmpty { Text("此区间尚无该指标的有效观察值").foregroundStyle(.secondary) } }
        .accessibilityLabel(metric.title + "历史，单位" + metric.unit + "，有效观察\(values.count)个，缺口未连接")
    }

    @MainActor private func load() async {
        let token = UUID(); session = token; points = []; error = nil; loading = false
        guard let node else { return }
        let end = Date(), start = end.addingTimeInterval(-hours * 3_600)
        from = start; to = end; loading = true
        defer { if session == token { loading = false } }
        do {
            let result = try await store.resourceHistory(node: node, from: start, to: end)
            guard session == token, !Task.isCancelled else { return }
            points = result
        } catch { if session == token, !Task.isCancelled { self.error = error.localizedDescription } }
    }
}
