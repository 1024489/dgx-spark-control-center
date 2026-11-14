import SwiftUI
import Combine
import SparkCore

private typealias IngressState<Value> = SwiftUI.State<Value>
private struct IngressContext {
    let controller: NodeConnection, identity: String, generation: UUID
    @MainActor func matches(_ store: AppStore) -> Bool { generation == store.controlGeneration && controller == (try? store.management().node) && store.capabilities?.identity == identity && store.capabilities?.role == "admin" }
}

struct IngressMigrationConsoleView: View {
    @EnvironmentObject var store: AppStore
    @IngressState private var source: IngressContext?
    @IngressState private var caps: ControllerCapabilities?
    @IngressState private var direction = "apply"
    @IngressState private var plan: IngressMigrationPlan?
    @IngressState private var receivedAt: Date?
    @IngressState private var uptime: Double?
    @IngressState private var confirmed = false
    @IngressState private var busy = false
    @IngressState private var error: String?
    @IngressState private var notice: String?
    var body: some View {
        GroupBox("入口保护迁移") {
            VStack(alignment: .leading, spacing: 12) {
                Text("将已停止的入口迁移到缺少开放许可就保持关闭的保护配置。迁移或回退完成均不启动模型、不恢复业务入口。")
                HStack {
                    Picker("配置动作", selection: $direction) { Text("应用入口保护").tag("apply"); Text("按原备份回退").tag("rollback"); Text("按新来源继任").tag("successor") }.frame(maxWidth: 300).disabled(busy).accessibilityIdentifier("ingress.direction")
                    Button("刷新迁移能力") { Task { await load() } }.disabled(busy)
                    Button("生成迁移确认计划") { Task { await preview() } }.disabled(busy || source?.matches(store) != true || caps?.allowsIngressPreview != true || direction == "successor" && caps?.allowsIngressSubmit(.migrateIngressSuccessor) != true).accessibilityIdentifier("ingress.preview")
                }
                if caps?.allowsIngressPreview != true { Text("尚未取得兼容的管理员迁移能力，请核对管理连接、身份及配套组件。").font(.caption).foregroundStyle(.secondary) }
                if let plan, source?.matches(store) == true {
                    IngressPlanSummary(plan: plan)
                    TimelineView(.periodic(from: .now, by: 1)) { clock in
                        let fresh = plan.isFresh(at: clock.date) && uptime.map { (0...120).contains(ProcessInfo.processInfo.systemUptime - $0) } == true
                        Toggle("已核对影响和原备份，按此计划提交", isOn: $confirmed).disabled(busy || !fresh).accessibilityIdentifier("ingress.confirm")
                        HStack {
                            Button("提交入口配置任务") { Task { await submit() } }.disabled(busy || !confirmed || !fresh || caps?.allowsIngressSubmit(plan.schemaVersion == 2 ? .migrateIngressSuccessor : .migrateIngress) != true).accessibilityIdentifier("ingress.submit")
                            if !fresh { Text("本次确认已过期，请重新生成计划。").font(.caption).foregroundStyle(.orange) }
                        }
                    }
                }
                if busy { ProgressView().controlSize(.small) }
                if let notice { Text(notice).font(.caption).textSelection(.enabled) }
                if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            }.padding(8).frame(maxWidth: .infinity, alignment: .leading)
        }.task { await load() }.onChange(of: direction) { _, _ in invalidate() }
    }
    private func invalidate() { plan = nil; confirmed = false; receivedAt = nil; uptime = nil; notice = nil; error = nil }
    private func load() async {
        guard !busy else { return }; busy = true; invalidate(); defer { busy = false }; let generation = store.controlGeneration
        do {
            let client = try store.management(), caps: ControllerCapabilities = try await client.call("system.capabilities")
            try Task.checkCancellation(); guard generation == store.controlGeneration, client.node == (try? store.management().node) else { return }
            self.caps = caps; source = caps.allowsIngressPreview ? IngressContext(controller: client.node, identity: caps.identity, generation: generation) : nil
        } catch is CancellationError { }
        catch { if generation == store.controlGeneration { caps = nil; source = nil; self.error = "迁移能力未读取：" + error.localizedDescription } }
    }
    private func preview() async {
        guard !busy, let source, source.matches(store) else { return }; busy = true; invalidate(); defer { busy = false }; let selected = direction
        do {
            let method = selected == "successor" ? "ingress.successor.preview" : "ingress.preview"
            let parameters: [String: RPCValue] = selected == "successor" ? [:] : ["direction": .string(selected)]
            let value: IngressMigrationPlan = try await ManagementClient(node: source.controller).call(method, parameters)
            try Task.checkCancellation(); guard source.matches(store), selected == direction else { return }; try value.validate(direction: selected == "successor" ? "apply" : selected, identity: source.identity)
            guard value.schemaVersion == (selected == "successor" ? 2 : 1) else { throw ValidationError("返回的迁移计划类型与所选动作不一致") }
            plan = value; receivedAt = Date(); uptime = ProcessInfo.processInfo.systemUptime
        } catch is CancellationError { }
        catch { if source.matches(store) { self.error = "迁移计划未生成：" + error.localizedDescription } }
    }
    private func submit() async {
        guard !busy, confirmed, let source, source.matches(store), let plan, let receivedAt, plan.isFresh(at: Date()), uptime.map({ (0...120).contains(ProcessInfo.processInfo.systemUptime - $0) }) == true else { return }
        guard direction == "successor" ? plan.schemaVersion == 2 && plan.direction == "apply" : plan.schemaVersion == 1 && plan.direction == direction else { invalidate(); error = "所选动作已变化，请重新生成确认计划。"; return }
        busy = true; confirmed = false; defer { busy = false }
        let accepted = await store.submitIngress(plan, direction: plan.direction, controller: source.controller, identity: source.identity, generation: source.generation, receivedAt: receivedAt)
        guard source.matches(store) else { return }; self.plan = nil
        notice = accepted ? "原迁移任务已受理，请在任务中心查看原编号及结果。" : "尚未确认受理，请查看主窗口反馈；若有待确认记录，请沿原记录查询。"
    }
}

private struct IngressPlanSummary: View {
    let plan: IngressMigrationPlan
    var body: some View {
        VStack(alignment: .leading, spacing: 7) {
            Text((plan.schemaVersion == 2 ? "按新来源继任" : plan.direction == "apply" ? "应用入口保护" : "按原备份回退") + " · " + plan.nodeID).font(.headline)
            if case let .object(predecessor)? = plan.raw["predecessor"], case let .string(id)? = predecessor["migration_id"], case let .string(source)? = predecessor["source_sha256"], case let .string(ledger)? = predecessor["ledger_sha256"], case let .string(current)? = plan.spec["source_sha256"] {
                Text("前驱迁移：" + id + " · 原意图已撤销，继任使用新的来源确认。").font(.caption.monospaced()).textSelection(.enabled)
                Text("前驱来源：" + source).font(.caption.monospaced()).textSelection(.enabled)
                Text("前驱屏障：" + ledger).font(.caption.monospaced()).textSelection(.enabled)
                Text("本次来源：" + current).font(.caption.monospaced()).textSelection(.enabled)
            }
            Text("影响五份入口配置、旧入口实现与启动脚本、配置清单及策略和交接记录。").font(.caption)
            Text("原计划采样时，三个入口均已停止，写入者处于交接保护状态。此次文件操作不启动入口，后续开放及服务恢复须另外确认。").font(.caption)
            Text("配置：" + plan.configurationNames.joined(separator: "、")).font(.caption)
            Text("原迁移：" + plan.migrationID + " · 已分配命令序号\(plan.commandRevision)").font(.caption.monospaced()).textSelection(.enabled)
            Text("原备份计划：" + (plan.nodePlanSHA256 ?? (plan.direction == "apply" ? "本次准备时保存并核对" : "尚无Node计划，本次回退只保存撤销记录"))).font(.caption.monospaced()).textSelection(.enabled)
            Text("本次启动：" + plan.currentBoot + " · 确认截止 " + Date(timeIntervalSince1970: plan.expiresAt).formatted(date: .omitted, time: .standard)).font(.caption)
            Text("确认摘要：" + plan.sha256).font(.caption.monospaced()).textSelection(.enabled)
        }.padding(10).frame(maxWidth: .infinity, alignment: .leading).background(.background, in: RoundedRectangle(cornerRadius: 8))
    }
}

struct IngressMigrationTaskDetailsView: View {
    @EnvironmentObject var store: AppStore
    @Environment(\.dismiss) private var dismiss
    let reference: ManagedTask
    @IngressState private var source: IngressContext?
    @IngressState private var original: IngressMigrationPlan?
    @IngressState private var latest: ManagedTask?
    @IngressState private var parent: ManagedTask?
    @IngressState private var events: [TaskEvent] = []
    @IngressState private var observation: IngressMigrationObservation?
    @IngressState private var result: IngressMigrationResult?
    @IngressState private var review: IngressRecoveryPlan?
    @IngressState private var receivedAt: Date?
    @IngressState private var uptime: Double?
    @IngressState private var confirmed = false
    @IngressState private var busy = false
    @IngressState private var error: String?
    @IngressState private var notice: String?
    @IngressState private var confirmingCancel = false
    private let timer = Timer.publish(every: 3, on: .main, in: .common).autoconnect()
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack { Text(reference.action == "recover_ingress" ? "原迁移恢复申请" : "原入口迁移任务").font(.title2.bold()); Spacer(); Button("关闭") { dismiss() } }
            Text(reference.id).font(.caption.monospaced()).textSelection(.enabled)
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    if let source, source.matches(store), let original, let latest, let parent {
                        Text("当前阶段：" + taskStatus(latest.status)).font(.headline)
                        if latest.id != parent.id { Text("父迁移：" + parent.id + " · " + taskStatus(parent.status)).font(.caption).textSelection(.enabled) }
                        IngressPlanSummary(plan: original)
                        if let result {
                            Text("确认结果：" + (result.direction == "apply" ? "保护配置已迁移，任务完成时入口关闭" : result.observation.found ? "已按原备份回退" : "尚未准备，已阻止迟到的旧准备命令")).font(.callout)
                            if let requestID = result.recoveryRequestID { Text("关联明确恢复申请：" + requestID).font(.caption.monospaced()).textSelection(.enabled) }
                        } else if let observation { Text("上次节点核对：" + (observation.phase ?? "原计划尚未准备") + " · 尚待原任务确认").font(.callout) }
                        else if latest.action == "recover_ingress" { Text("本次恢复申请尚无确认完成结果。").font(.caption).foregroundStyle(.secondary) }
                        Text("文件配置结果、入口开放、模型服务和业务验证分别核对。待核查会保留影响锁，退出或断线不会自动继续或回退。").font(.caption).foregroundStyle(.secondary)
                        if parent.status == "needs_attention" && (latest.action != "recover_ingress" || !["queued", "checking", "running", "verifying"].contains(latest.status)) {
                            HStack { Button("预览继续原迁移") { Task { await previewRecovery("apply") } }.disabled(busy); Button("预览回退原迁移") { Task { await previewRecovery("rollback") } }.disabled(busy) }.accessibilityIdentifier("ingress.recovery-actions")
                        }
                        if let review {
                            Text((review.unpreparedSourceSHA256 != nil ? "仅撤销未准备的旧意图" : review.direction == "apply" ? "明确继续" : "明确回退") + " · 原任务 " + review.parentTaskID).font(.headline)
                            Text("当前启动：" + review.currentBoot + " · 已分配命令序号\(review.commandRevision)").font(.caption.monospaced()).textSelection(.enabled)
                            Text("原备份：" + (review.nodePlanSHA256 ?? (review.direction == "apply" ? "尚无Node计划，本次继续将先保存原备份并准备" : "尚无Node计划，回退将保存阻止迟到准备的撤销记录"))).font(.caption)
                            if let currentSource = review.unpreparedSourceSHA256 {
                                if case let .string(hash)? = original.spec["source_sha256"] { Text("原来源：" + hash).font(.caption.monospaced()).textSelection(.enabled) }
                                Text("本次核对来源：" + currentSource).font(.caption.monospaced()).textSelection(.enabled)
                                Text("本次核对三个入口均停止，写入者处于交接保护状态。只保存阻止迟到准备的撤销记录，文件保持当前内容；新来源迁移和服务恢复须另外确认。").font(.caption)
                            }
                            TimelineView(.periodic(from: .now, by: 1)) { clock in
                                let fresh = (review.createdAt - 5...review.expiresAt).contains(clock.date.timeIntervalSince1970) && uptime.map { (0...120).contains(ProcessInfo.processInfo.systemUptime - $0) } == true
                                Toggle("已核对原任务、当前状态和恢复方向", isOn: $confirmed).disabled(busy || !fresh).accessibilityIdentifier("ingress.recovery-confirm")
                                Button("提交本次明确恢复申请") { Task { await submitRecovery() } }.disabled(busy || !confirmed || !fresh).accessibilityIdentifier("ingress.recovery-submit")
                                if !fresh { Text("恢复确认已过期，请重新预览。").font(.caption).foregroundStyle(.orange) }
                            }
                        }
                        ForEach(events) { Text(Date(timeIntervalSince1970: $0.at).formatted(date: .omitted, time: .standard) + " · " + $0.message).font(.caption).textSelection(.enabled) }
                        Button(latest.action == "recover_ingress" ? "请求取消本次恢复申请" : "请求停止原迁移", role: .destructive) { confirmingCancel = true }.disabled(busy || !latest.canRequestCancel).accessibilityIdentifier("ingress.cancel")
                    } else { Text("尚未取得当前身份下的原迁移记录，请核对连接后刷新。").foregroundStyle(.secondary) }
                    if let notice { Text(notice).font(.caption).textSelection(.enabled) }; if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
                }.frame(maxWidth: .infinity, alignment: .leading)
            }
            HStack { Button("刷新原任务") { invalidateReview(); Task { await load() } }.disabled(busy); if busy { ProgressView().controlSize(.small) } }
        }.padding(24).frame(width: 780, height: 680).task { await load() }.onReceive(timer) { _ in Task { if review == nil { await load() } } }
            .confirmationDialog("请求停止本次入口操作？", isPresented: $confirmingCancel, titleVisibility: .visible) {
                Button("请求停止", role: .destructive) { Task { await cancel() } }; Button("返回", role: .cancel) { }
            } message: { Text("尚无命令时可直接取消；已有意图时保留原任务和影响锁，须明确继续或回退。取消原迁移不会撤销另外已受理的恢复申请。") }
    }
    private func invalidateReview() { review = nil; receivedAt = nil; uptime = nil; confirmed = false }
    private func load() async {
        guard !busy else { return }; busy = true; defer { busy = false }; let generation = store.controlGeneration
        do {
            let client = try store.management(), caps: ControllerCapabilities = try await client.call("system.capabilities")
            guard caps.role == "admin", caps.ingressTasks == true, caps.ingressHistoryPlans == true, caps.ingressMigrationProtocol == 2 else { throw ValidationError("当前身份或组件不能读取入口迁移记录") }
            let task: ManagedTask = try await client.call("tasks.get", ["task_id": .string(reference.id)])
            let records: [String: RPCValue] = try await client.call("tasks.result", ["task_id": .string(reference.id)])
            let original: IngressMigrationPlan, parent: ManagedTask, recoveryPlan: IngressRecoveryPlan?
            if ["migrate_ingress", "migrate_ingress_successor"].contains(task.action) {
                guard case let .object(raw)? = records["ingress-plan"] else { throw ValidationError("原迁移任务缺少完整计划") }
                original = try IngressMigrationPlan(raw: raw); try original.validateTask(task, reference: reference); parent = task; recoveryPlan = nil
            } else {
                guard task.id == reference.id, case let .object(raw)? = records["ingress-recovery-plan"], case let .string(parentID)? = raw["parent_task_id"], parentID.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil else { throw ValidationError("原恢复申请缺少父迁移引用") }
                parent = try await client.call("tasks.get", ["task_id": .string(parentID)])
                let parentRecords: [String: RPCValue] = try await client.call("tasks.result", ["task_id": .string(parentID)])
                guard parent.id == parentID, case let .object(rawPlan)? = parentRecords["ingress-plan"] else { throw ValidationError("父迁移原计划缺失") }
                original = try IngressMigrationPlan(raw: rawPlan); try original.validateTask(parent)
                let recovery = try IngressRecoveryPlan(raw: raw, original: original, taskID: parentID); try recovery.validateTask(task, reference: reference); recoveryPlan = recovery
            }
            var observation: IngressMigrationObservation?, result: IngressMigrationResult?
            let isMigration = ["migrate_ingress", "migrate_ingress_successor"].contains(task.action)
            let resultName = isMigration ? "ingress-result" : "ingress-recovery-result"
            if let value = records[resultName] {
                guard case let .object(rawResult) = value else { throw ValidationError("原任务结果封套无效") }
                let outcome = try IngressMigrationResult(raw: rawResult, original: original, task: task, recovery: recoveryPlan)
                if isMigration, let requestID = outcome.recoveryRequestID {
                    let request: ManagedTask = try await client.call("tasks.get", ["task_id": .string(requestID)])
                    let requestRecords: [String: RPCValue] = try await client.call("tasks.result", ["task_id": .string(requestID)])
                    guard request.id == requestID, case let .object(rawPlan)? = requestRecords["ingress-recovery-plan"], case let .object(rawOutcome)? = requestRecords["ingress-recovery-result"] else { throw ValidationError("关联恢复申请的原计划或结果缺失") }
                    let confirmed = try IngressRecoveryPlan(raw: rawPlan, original: original, taskID: parent.id)
                    let checked = try IngressMigrationResult(raw: rawOutcome, original: original, task: request, recovery: confirmed)
                    guard checked.raw == outcome.raw else { throw ValidationError("关联恢复申请不是原迁移的这次完成结果") }
                }
                result = outcome
            } else if isMigration, let value = records["ingress-observation"] {
                guard case let .object(saved) = value, case let .object(observed)? = saved["observation"] else { throw ValidationError("原迁移观察记录无效") }
                observation = try IngressMigrationObservation(raw: observed, original: original)
            }
            let events: [TaskEvent] = try await client.call("tasks.events", ["task_id": .string(task.id)])
            let context = IngressContext(controller: client.node, identity: caps.identity, generation: generation)
            try Task.checkCancellation(); guard context.matches(store) else { throw ValidationError("读取原迁移期间连接或身份已变化") }
            source = context; self.original = original; latest = task; self.parent = parent; self.events = events; self.observation = observation; self.result = result; error = nil
            if parent.status != "needs_attention" { invalidateReview() }
        } catch is CancellationError { }
        catch { if generation == store.controlGeneration { source = nil; original = nil; latest = nil; parent = nil; invalidateReview(); self.error = "原迁移读取未完成：" + error.localizedDescription } }
    }
    private func previewRecovery(_ direction: String) async {
        guard !busy, let source, source.matches(store), let original, let parent, parent.status == "needs_attention" else { return }; busy = true; invalidateReview(); error = nil; notice = nil; defer { busy = false }
        do {
            let method = original.schemaVersion == 2 ? "ingress.successor.recovery.preview" : "ingress.recovery.preview"
            let raw: [String: RPCValue] = try await ManagementClient(node: source.controller).call(method, ["task_id": .string(parent.id), "direction": .string(direction)])
            try Task.checkCancellation(); guard source.matches(store) else { return }
            let value = try IngressRecoveryPlan(raw: raw, original: original, taskID: parent.id); try value.validate(direction: direction, identity: source.identity, taskID: parent.id)
            let caps: ControllerCapabilities = try await ManagementClient(node: source.controller).call("system.capabilities")
            try Task.checkCancellation(); guard source.matches(store), caps.identity == source.identity, caps.allowsIngressRecovery(value) else { throw ValidationError("当前身份或组件未声明支持本次恢复确认版本") }
            review = value; receivedAt = Date(); uptime = ProcessInfo.processInfo.systemUptime
        } catch is CancellationError { }
        catch { if source.matches(store) { self.error = "明确恢复计划未生成：" + error.localizedDescription } }
    }
    private func submitRecovery() async {
        guard !busy, confirmed, let source, source.matches(store), let review, let parent, let receivedAt, uptime.map({ (0...120).contains(ProcessInfo.processInfo.systemUptime - $0) }) == true else { return }; busy = true; defer { busy = false }; confirmed = false
        let accepted = await store.submitIngressRecovery(review, direction: review.direction, taskID: parent.id, controller: source.controller, identity: source.identity, generation: source.generation, receivedAt: receivedAt)
        guard source.matches(store) else { return }; invalidateReview()
        notice = accepted ? "本次恢复申请已受理，请在任务中心查看独立申请及原迁移结果。" : "尚未确认受理，请查看主窗口反馈；若有待确认记录，请沿原记录查询。"
    }
    private func cancel() async { guard !busy, let latest, source?.matches(store) == true else { return }; invalidateReview(); await store.cancelTask(latest); await load() }
}
