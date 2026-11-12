import SwiftUI
import Charts
import AppKit
import SparkCore

private typealias UsageViewState<Value> = SwiftUI.State<Value>

struct APIUsageView: View {
    @EnvironmentObject var store: AppStore
    @UsageViewState private var dateFrom = Date()
    @UsageViewState private var dateTo = Date()
    @UsageViewState private var kind = "all"
    @UsageViewState private var caller = ""
    @UsageViewState private var model = ""
    @UsageViewState private var outcome = "all"
    @UsageViewState private var snapshot: UsageSnapshot?
    @UsageViewState private var records: [UsageRecord] = []
    @UsageViewState private var nextOffset: Int?
    @UsageViewState private var actor: String?
    @UsageViewState private var origin: NodeConnection?
    @UsageViewState private var originGeneration: UUID?
    @UsageViewState private var receivedAt: Date?
    @UsageViewState private var loading = false
    @UsageViewState private var error: String?
    @UsageViewState private var exportedURL: URL?

    private var filter: UsageFilter { UsageFilter(dateFrom: UsageFilter.day(dateFrom), dateTo: UsageFilter.day(dateTo), kind: kind, callerId: caller, model: model, outcome: outcome) }
    private var fresh: Bool { snapshot.map { value in receivedAt.map { (0..<Double(value.expiresIn)).contains(Date().timeIntervalSince($0)) } == true } == true }
    private var dateStyle: Date.FormatStyle { var value = Date.FormatStyle(date: .numeric, time: .shortened); value.timeZone = UsageFilter.calendar.timeZone; return value }

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            Text("统计只覆盖已登记入口。共享IP或网关不代表具体个人，Token缺报不会计为零。").foregroundStyle(.secondary)
            if store.capabilities?.usageQuery != true {
                GroupBox { Text("当前管理服务尚未接入原生用量查询。请在管理组件升级完成后刷新；此处不显示推测用量。").frame(maxWidth: .infinity, alignment: .leading) }
            } else {
                filters
                if loading { ProgressView("正在读取同一统计快照…") }
                if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
                if let snapshot {
                    sourceStatus(snapshot)
                    metrics(snapshot.summary)
                    trend(snapshot)
                    HStack(alignment: .top, spacing: 20) {
                        groups("来源", snapshot.callers, omitted: snapshot.callersOmitted)
                        groups("模型", snapshot.models, omitted: snapshot.modelsOmitted)
                    }
                    HStack {
                        Text("已观察明细 \(records.count) / " + (snapshot.totalRows.map(String.init) ?? "未知")).font(.headline)
                        Spacer()
                        Button("导出CSV与覆盖说明") { Task { await export(snapshot) } }.disabled(loading || !fresh || !snapshot.canExport)
                    }
                    if records.isEmpty { Text(snapshot.totalRows == nil ? "来源或覆盖范围未知，不能据此判断没有调用。" : "当前快照没有已观察请求；覆盖范围见上方说明。").foregroundStyle(.secondary) }
                    else { detailTable }
                    if nextOffset != nil { Button("读取下一页") { Task { await more(snapshot) } }.disabled(loading || !fresh) }
                    if !fresh { Text("冻结快照已过期，请重新查询后继续分页或导出。").foregroundStyle(.orange) }
                    if let exportedURL {
                        HStack {
                            Text("已保存CSV与覆盖说明：" + exportedURL.lastPathComponent).font(.caption).textSelection(.enabled)
                            Button("在Finder中显示") { NSWorkspace.shared.activateFileViewerSelecting([exportedURL]) }
                        }
                    }
                } else if !loading { Text("选择北京时间区间并查询，最多连续31日。").foregroundStyle(.secondary) }
            }
        }.environment(\.calendar, UsageFilter.calendar).environment(\.timeZone, UsageFilter.calendar.timeZone)
        .onChange(of: filter) { _, _ in clear() }
    }

    private var filters: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                DatePicker("开始日期", selection: $dateFrom, displayedComponents: .date)
                DatePicker("结束日期", selection: $dateTo, displayedComponents: .date)
                Picker("类型", selection: $kind) { Text("全部").tag("all"); Text("问答").tag("chat"); Text("向量").tag("embedding") }.frame(width: 150)
            }
            HStack {
                TextField("来源标识，留空全部", text: $caller).textFieldStyle(.roundedBorder)
                TextField("模型标识，留空全部", text: $model).textFieldStyle(.roundedBorder)
                Picker("结果", selection: $outcome) {
                    Text("全部").tag("all"); Text("成功").tag("success"); Text("错误").tag("error"); Text("取消").tag("canceled"); Text("未知").tag("unknown")
                }.frame(width: 160)
                Button("查询") { Task { await query() } }.buttonStyle(.borderedProminent)
            }
        }.disabled(loading)
    }

    private func sourceStatus(_ value: UsageSnapshot) -> some View {
        GroupBox {
            VStack(alignment: .leading, spacing: 7) {
                Text((value.source.label ?? "统计来源") + " · " + sourceLabel(value.source.status)).font(.headline)
                Text(value.selection.dateFrom + " 至 " + value.selection.dateTo + " · 北京时间").font(.subheadline)
                if let asOf = value.source.asOfMs { Text("来源采样截至 " + Date(timeIntervalSince1970: Double(asOf)/1000).formatted(dateStyle)).font(.caption).foregroundStyle(.secondary) }
                if !value.complete { Label("覆盖尚不完整，数值仅代表已观察记录", systemImage: "info.circle").foregroundStyle(.orange) }
                if let scope = value.source.scope { Text(scope).font(.caption).foregroundStyle(.secondary) }
                if let note = value.source.retentionNote { Text(note).font(.caption).foregroundStyle(.secondary) }
                if let warning = value.source.collectionWarning { Text(warning).font(.caption).foregroundStyle(.orange) }
                if let collector = value.source.collector {
                    Text("Token采集：" + (collector.alive == true ? "在线" : collector.alive == false ? "未运行" : "未知") + " · 排队 " + count(collector.queued) + " · 已报告丢弃 " + count(collector.dropped))
                        .font(.caption).foregroundStyle(.secondary)
                }
                ForEach(value.source.errors ?? [], id: \.self) { Text($0).font(.caption).foregroundStyle(.orange) }
            }.frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private func metrics(_ value: UsageSummary) -> some View {
        LazyVGrid(columns: [GridItem(.adaptive(minimum: 170))], alignment: .leading, spacing: 12) {
            metric("已观察调用", count(value.requests), "成功 " + count(value.success) + " · 错误 " + count(value.error))
            metric("取消 / 结果未知", count(value.canceled) + " / " + count(value.unknown), "未知结果不推断为成功")
            metric("平均 / P95", milliseconds(value.avgMs) + " / " + milliseconds(value.p95Ms), "已回报耗时 \(value.durationKnown) 条")
            metric("已回报总Token", count(value.totalTokens), "有Token回报 \(value.totalTokensKnown) / " + count(value.requests) + " 条")
        }
    }
    private func metric(_ title: String, _ value: String, _ note: String) -> some View {
        VStack(alignment: .leading, spacing: 7) { Text(title).font(.subheadline).foregroundStyle(.secondary); Text(value).font(.title3.bold()); Text(note).font(.caption).foregroundStyle(.secondary) }
            .frame(maxWidth: .infinity, alignment: .leading).padding(12).background(.background, in: RoundedRectangle(cornerRadius: 10))
    }
    private func trend(_ value: UsageSnapshot) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("小时趋势 · 已观察调用").font(.headline)
            if let start = try? UsageFilter.date(value.selection.dateFrom), let last = try? UsageFilter.date(value.selection.dateTo), start <= last {
                Chart(Array(value.hourly.enumerated()), id: \.offset) { _, point in
                    if let time = point.timestampMs, let requests = point.summary.requests {
                        BarMark(x: .value("北京时间", Date(timeIntervalSince1970: Double(time)/1000)), y: .value("已观察调用", requests))
                    }
                }.chartXScale(domain: start...last.addingTimeInterval(86_400))
                    .frame(height: 180).chartXAxis { AxisMarks(values: .automatic(desiredCount: 6)) { _ in AxisGridLine(); AxisValueLabel(format: dateStyle) } }
            }
            Text("未知或未覆盖时段留空，不填成零调用。").font(.caption).foregroundStyle(.secondary)
        }
    }
    private func groups(_ title: String, _ values: [UsageStat], omitted: Int) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(title + "统计").font(.headline)
            ForEach(Array(values.enumerated()), id: \.offset) { _, row in
                HStack { Text(row.name ?? row.key ?? "未知").lineLimit(2); Spacer(); Text(count(row.summary.requests)).monospacedDigit() }.font(.caption)
            }
            if omitted > 0 { Text("仅显示前200组，另有\(omitted)组；可按标识筛选明细。").font(.caption).foregroundStyle(.secondary) }
        }.frame(maxWidth: .infinity, alignment: .leading)
    }
    private var detailTable: some View {
        Table(records) {
            TableColumn("北京时间") { Text(Date(timeIntervalSince1970: Double($0.timestampMs)/1000).formatted(dateStyle)) }.width(min: 130, ideal: 150)
            TableColumn("类型 / 入口") { Text(($0.kind == "chat" ? "问答" : "向量") + " / " + $0.route) }.width(min: 80, ideal: 100)
            TableColumn("来源") { Text($0.caller).help($0.callerId) }.width(min: 110, ideal: 150)
            TableColumn("模型") { Text($0.model).help($0.model) }.width(min: 120, ideal: 180)
            TableColumn("结果") { Text(outcomeLabel($0.outcome)) }.width(65)
            TableColumn("耗时") { Text(milliseconds($0.durationMs)) }.width(85)
            TableColumn("Token") { Text(count($0.totalTokens)) }.width(85)
        }.frame(height: 320)
    }

    private func clear() { snapshot = nil; records = []; nextOffset = nil; actor = nil; origin = nil; originGeneration = nil; receivedAt = nil; error = nil; exportedURL = nil }
    private func count(_ value: Int?) -> String { value.map { $0.formatted() } ?? "未知" }
    private func milliseconds(_ value: Double?) -> String { value.map { $0.formatted(.number.precision(.fractionLength(1))) + " ms" } ?? "未知" }
    private func sourceLabel(_ value: String) -> String { ["ok": "可读取", "partial": "部分可读取", "unavailable": "不可达或未通过核对", "not_configured": "未登记"][value] ?? "未知" }
    private func outcomeLabel(_ value: String) -> String { ["success": "成功", "error": "错误", "canceled": "取消", "unknown": "未知"][value] ?? "未知" }

    private func context(_ generation: UUID, _ node: NodeConnection) throws {
        guard generation == store.controlGeneration, try store.management().node == node else { throw ValidationError("管理连接已变化，请重新查询") }
    }
    private func capabilities(_ client: ManagementClient, generation: UUID, identity: String? = nil) async throws -> String {
        try context(generation, client.node)
        let value: ControllerCapabilities = try await client.call("system.capabilities")
        try context(generation, client.node)
        guard value.usageQuery == true, identity == nil || identity == value.identity else { throw ValidationError("用量能力或认证身份变化，请重新查询") }
        return value.identity
    }
    private func query() async {
        guard !loading else { return }
        let requested = filter, generation = store.controlGeneration
        clear(); loading = true; defer { loading = false }
        do {
            try requested.validate(); let client = try store.management()
            let identity = try await capabilities(client, generation: generation)
            let value: UsageSnapshot = try await client.call("usage.query", requested.parameters)
            try context(generation, client.node); guard requested == filter else { throw ValidationError("筛选已变化") }
            try value.validate(expected: requested)
            snapshot = value; records = value.recent; nextOffset = value.nextOffset; actor = identity; origin = client.node; originGeneration = generation; receivedAt = Date()
        } catch { if generation == store.controlGeneration { self.error = error.localizedDescription } }
    }
    private func more(_ snapshot: UsageSnapshot) async {
        guard !loading, fresh, let offset = nextOffset, let actor, let origin, let generation = originGeneration else { return }
        loading = true; defer { loading = false }
        do {
            let client = ManagementClient(node: origin); _ = try await capabilities(client, generation: generation, identity: actor)
            let page: UsagePage = try await client.call("usage.page", ["query_id": .string(snapshot.queryId), "offset": .int(offset), "limit": .int(100)])
            try context(generation, client.node); guard self.snapshot?.queryId == snapshot.queryId else { throw ValidationError("统计快照已变化") }
            try page.validate(snapshot: snapshot, offset: offset, existingIDs: Set(records.map(\.id)))
            records += page.records; nextOffset = page.nextOffset; error = nil
        } catch { if generation == store.controlGeneration { self.error = error.localizedDescription } }
    }
    private func export(_ snapshot: UsageSnapshot) async {
        guard !loading, fresh, snapshot.canExport, let actor, let origin, let generation = originGeneration else { return }
        let panel = NSOpenPanel(); panel.canChooseDirectories = true; panel.canChooseFiles = false; panel.allowsMultipleSelection = false
        panel.prompt = "选择导出位置"; panel.message = "将生成新文件夹，包含 requests.csv 与 coverage.json 覆盖说明。"
        guard panel.runModal() == .OK, let directory = panel.url else { return }
        loading = true; defer { loading = false }
        do {
            let client = ManagementClient(node: origin); _ = try await capabilities(client, generation: generation, identity: actor)
            var result = try UsageExport(snapshot: snapshot)
            repeat {
                let offset = result.rowCount
                let detail: UsagePage?
                if offset == 0 { detail = nil }
                else { detail = try await client.call("usage.page", ["query_id": .string(snapshot.queryId), "offset": .int(offset), "limit": .int(100)]) }
                let page: UsageCSVPage = try await client.call("usage.csv", ["query_id": .string(snapshot.queryId), "offset": .int(result.rowCount), "limit": .int(100)])
                try context(generation, client.node); guard self.snapshot?.queryId == snapshot.queryId else { throw ValidationError("统计快照已变化") }
                try result.append(page, records: detail)
            } while !result.isComplete
            _ = try await capabilities(client, generation: generation, identity: actor)
            exportedURL = try result.write(to: directory); error = nil
        } catch { if generation == store.controlGeneration { self.error = "未发布本次导出：" + error.localizedDescription } }
    }
}
