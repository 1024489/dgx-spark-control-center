import Foundation
import CryptoKit
import SparkCore

private struct SamplingLiveEvent: Codable {
    let leaseId: String
    let nodeId: String
    let kind: String
    let started: Double
    var finished: Double?
    var online: Bool?
    var injectedMarkerConfirmed: Bool?
    var failuresAfter: Int?
    var nextAttempt: Double?
}

@MainActor
private final class SamplingLiveJourney {
    let nodes: [NodeConnection]
    let healthyID: String
    let delayedID: String
    let program: String
    private var schedule = SamplingSchedule()
    private var tasks: [UUID: Task<Void, Never>] = [:]
    private(set) var events: [SamplingLiveEvent] = []
    private var attempts: [String: Int] = [:]
    private(set) var peak = 0
    private var fatal: String?
    private let marker = "native-sampling-readonly-fixture"

    init(nodes: [NodeConnection], healthyID: String, program: String) throws {
        guard nodes.count == 2, let delayed = nodes.first(where: { $0.id != healthyID }), nodes.contains(where: { $0.id == healthyID }) else {
            throw ValidationError("双机调度验收需要原登记的两台设备，不自动增加其他节点")
        }
        self.nodes = nodes; self.healthyID = healthyID; delayedID = delayed.id; self.program = program
        try schedule.synchronize(nodes)
    }

    func run() async throws {
        let started = ProcessInfo.processInfo.systemUptime
        while true {
            let now = ProcessInfo.processInfo.systemUptime
            if now-started > 65 { fatal = "双机调度验收未在预期时间取得恢复证据" }
            let finished = reachedGoal()
            if (finished || fatal != nil), tasks.isEmpty { break }
            if !finished, fatal == nil {
                for lease in try schedule.start(now: now) {
                    let attempt = (attempts[lease.node.id] ?? 0)+1; attempts[lease.node.id] = attempt
                    let injected = lease.node.id == delayedID && attempt <= 2
                    let delay = injected && attempt == 1 ? 18 : 0
                    let kind = injected ? "injected_readonly_response" : "actual_resource_probe"
                    let source: String
                    if injected {
                        // 仅在本次临时stdin程序返回带标识的模拟失败，不改设备、配置或服务，不写真实资源历史。
                        source = program + "\nimport time\ntime.sleep(\(delay))\nprint(json.dumps({'online':False,'resources':{'sampled_at':time.time(),'errors':{'simulation':'\(marker)'}},'memory':{},'services':[]}))\nraise SystemExit(0)\n"
                    } else { source = program }
                    events.append(SamplingLiveEvent(leaseId: lease.id.uuidString, nodeId: lease.node.id, kind: kind, started: now))
                    tasks[lease.id] = Task.detached(priority: .utility) { [weak self] in
                        let sample: DeviceSample?
                        do { sample = try await ReadOnlySampler.sample(node: lease.node, program: source) }
                        catch { sample = nil }
                        await self?.complete(lease, sample: sample, injected: injected)
                    }
                }
                peak = max(peak, schedule.activeCount)
                guard peak <= SamplingSchedule.parallelLimit else { throw ValidationError("采样并发超过声明上限") }
            }
            try await Task.sleep(nanoseconds: 250_000_000)
        }
        if let fatal { throw ValidationError(fatal) }
        let delayed = events.filter { $0.nodeId == delayedID }
        guard delayed.count == 3, delayed[0].injectedMarkerConfirmed == true, delayed[1].injectedMarkerConfirmed == true,
              delayed[0].finished.map({ $0-delayed[0].started >= 17 }) == true,
              delayed[0].failuresAfter == 1, delayed[1].failuresAfter == 2, delayed[2].failuresAfter == 0,
              delayed[0].nextAttempt.map({ abs($0-(delayed[0].finished ?? 0)-10) < 0.001 }) == true,
              delayed[1].nextAttempt.map({ abs($0-(delayed[1].finished ?? 0)-20) < 0.001 }) == true,
              delayed[1].started >= (delayed[0].nextAttempt ?? .infinity), delayed[2].started >= (delayed[1].nextAttempt ?? .infinity),
              reachedGoal(), schedule.activeCount == 0 else { throw ValidationError("双机调度证据未覆盖慢响应隔离、真实退避和恢复") }
    }

    private func reachedGoal() -> Bool {
        let slow = events.filter { $0.nodeId == delayedID }
        guard slow.count >= 3, slow[2].online == true, let firstFinished = slow[0].finished else { return false }
        return events.contains { $0.nodeId == healthyID && $0.online == true && $0.started >= slow[0].started+10 && ($0.finished ?? .infinity) < firstFinished }
    }

    private func complete(_ lease: SamplingLease, sample: DeviceSample?, injected: Bool) {
        tasks.removeValue(forKey: lease.id)
        let now = ProcessInfo.processInfo.systemUptime
        do {
            let accepted = try schedule.finish(lease, succeeded: sample?.online == true, now: now)
            guard accepted, let index = events.firstIndex(where: { $0.leaseId == lease.id.uuidString }) else { throw ValidationError("实际回调未匹配原调度租约") }
            let confirmed = sample?.online == false && sample?.resources.errors["simulation"] == marker
            if injected && !confirmed { fatal = "临时只读模拟响应未被原生准确接收，不能把网络失败当作注入成功" }
            if !injected && (sample?.online != true || (sample?.memory.total ?? 0) <= 0) { fatal = "实际设备资源采样未取得有效响应" }
            events[index].finished = now; events[index].online = sample?.online
            events[index].injectedMarkerConfirmed = injected ? confirmed : nil
            events[index].failuresAfter = schedule.states[lease.node.id]?.failures
            events[index].nextAttempt = schedule.states[lease.node.id]?.nextAttemptUptime
            print(lease.node.id + "：" + (injected ? "已确认本次只读模拟响应" : "实际资源采样成功") + "，原调度租约已释放。")
        } catch { fatal = error.localizedDescription }
    }
}

@MainActor
func liveSamplingChecks(configurationURL: URL, programURL: URL) async throws {
    let original = try Data(contentsOf: configurationURL), config = try ConnectionConfig.decode(original)
    guard let head = config.controllerNodeId else { throw ValidationError("请保留原协调节点选择") }
    let program = try String(contentsOf: programURL, encoding: .utf8)
    let journey = try SamplingLiveJourney(nodes: config.nodes, healthyID: head, program: program)
    try await journey.run()
    guard try Data(contentsOf: configurationURL) == original else { throw ValidationError("调度验收期间原连接变化") }
    let encoder = JSONEncoder(); encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    let eventData = try encoder.encode(journey.events)
    let receipt: [String: Any] = ["version": 1, "configuration_sha256": SHA256.hash(data: original).map { String(format: "%02x", $0) }.joined(),
        "configuration_unchanged": true, "healthy_node_id": journey.healthyID, "injected_node_id": journey.delayedID,
        "original_node_ids": config.nodes.map(\.id), "events": try JSONSerialization.jsonObject(with: eventData), "peak_in_flight": journey.peak,
        "declared_parallel_limit": SamplingSchedule.parallelLimit, "model_requests": false, "configurations_saved": false, "resource_history_written": false,
        "injection_scope": "仅临时stdin返回带标识的模拟响应，设备实际状态未改变"]
    let destination = configurationURL.deletingLastPathComponent().appendingPathComponent("native-sampling-"+UUID().uuidString+".local.json")
    try JSONSerialization.data(withJSONObject: receipt, options: [.prettyPrinted, .sortedKeys]).write(to: destination, options: .atomic)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: destination.path)
    print("双机调度验收通过：慢响应期间健康设备继续更新，带标识的两次模拟失败依次退避10/20秒后恢复；原连接未改、未写真实资源历史。证据："+destination.lastPathComponent)
}
